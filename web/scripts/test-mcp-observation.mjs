/**
 * Run: rtk proxy node web/scripts/test-mcp-observation.mjs
 * Actual TSX compiled in memory; deterministic hooks, network and time, no
 * services, configuration, DOM or dependencies beyond the existing Vite.
 * The exported host is also used by test-mcp-activity.mjs.
 */
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { resolve } from 'node:path'
import { setImmediate as nextTurn } from 'node:timers/promises'
import { test } from 'node:test'
import vm from 'node:vm'
import { build } from 'vite'

export async function compileComponent(filename) {
  const sourceFile = filename.endsWith('.ts') ? filename : `${filename}.tsx`
  const componentPath = fileURLToPath(new URL(`../src/components/panels/agent/${sourceFile}`, import.meta.url))
  const inlinedAgentModules = [
    'useAgentAttachments',
    'useAgentFiles',
    'useAgentKnowledge',
    'useAgentRun',
    'useAgentInteractions',
    'useAgentChat',
    'useAgentHistoryScroll',
    'useAgentCommandCatalog',
    'useAgentComposer',
    'botListUtils',
    'AgentChatMessages',
    'AgentAssetDrawer',
    'runUtils',
  ]
  const built = await build({
    configFile: false, root: fileURLToPath(new URL('../', import.meta.url)), publicDir: false, logLevel: 'silent',
    build: {
      write: false, emptyOutDir: false, minify: false, sourcemap: false,
      lib: { entry: componentPath, formats: ['cjs'] },
      rollupOptions: {
        external: (id, importer) =>
          Boolean(importer)
          && !inlinedAgentModules.some((moduleName) =>
            id === `./agent/${moduleName}`
            || id === `./${moduleName}`
            || id === `./${moduleName}.ts`
            || id === `./${moduleName}.tsx`
            || id.endsWith(`/agent/${moduleName}`)
            || id.endsWith(`/agent/${moduleName}.ts`)
            || id.endsWith(`/agent/${moduleName}.tsx`)
          ),
      },
    },
  })
  const output = (Array.isArray(built) ? built : [built]).flatMap(bundle => bundle.output)
  assert.equal(output.length, 1, 'Expected one component chunk without bundled runtime imports')
  assert.equal(output[0].type, 'chunk')
  return new vm.Script(output[0].code, { filename: componentPath })
}

export function mountComponent(t, compiled, name, initialProps, extraModules = []) {
  const hooks = [], effects = [], sent = [], timers = new Map()
  let props = { ...initialProps }, cursor = 0, dirty = true, mounted = true, tree
  let clock = 0, timerId = 0, identity = 'synthetic-observation-identity'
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
        assert.ok(mounted, 'An unmounted component received a state update')
        const value = typeof update === 'function' ? update(slot.value) : update
        if (!Object.is(value, slot.value)) { slot.value = value; dirty = true }
      }]
    },
    useRef(initial) { return hook('ref', () => ({ current: initial })) },
    useMemo(factory) { hook('memo', () => ({})); return factory() },
    useEffect(effect, dependencies) {
      const slot = hook('effect', () => ({ dependencies: undefined, cleanup: undefined }))
      slot.effect = effect
      if (dependencies === undefined || slot.dependencies === undefined || dependencies.length !== slot.dependencies.length
        || dependencies.some((value, index) => !Object.is(value, slot.dependencies[index]))) {
        effects.push(() => { slot.cleanup?.(); slot.cleanup = effect() })
        slot.dependencies = dependencies?.slice()
      }
    },
  }
  const jsx = (type, elementProps, key) => ({ type, props: elementProps || {}, key })
  const modules = new Map([
    ['@/components/common/MarkdownEditor', { MarkdownEditor: 'MarkdownEditor' }],
    ['@/components/common/ConfirmationDialog', { ConfirmationDialog: 'ConfirmationDialog' }],
    ['@/components/common/dialogStyles', { dialogStyles: {} }],
    ['@/components/common/MarkdownView', { MarkdownView: 'MarkdownView' }],
    ['./ScriptSkillEditor', { ScriptSkillDirectTest: 'ScriptSkillDirectTest' }],
    ['@/components/common/CodeEditor', { CodeEditor: 'CodeEditor' }],
    ['./SkillPackagePanel', { SkillPackagePanel: 'SkillPackagePanel' }],
    ['./ExtensionHistoryPanel', { ExtensionHistoryPanel: 'ExtensionHistoryPanel' }],
    ['./McpToolList', { McpToolList: 'McpToolList' }],
    ['./McpPackageInstallPanel', { McpPackageInstallPanel: 'McpPackageInstallPanel', McpBuildStatus: 'McpBuildStatus' }],
    ['./McpAgentToolsPanel', { McpAgentToolsPanel: 'McpAgentToolsPanel' }],
    ['./McpRuntimeVersionsPanel', { McpRuntimeVersionsPanel: 'McpRuntimeVersionsPanel' }],
    ['./McpConfigImportPanel', { McpConfigImportPanel: 'McpConfigImportPanel' }],
    ['react', react], ['react/jsx-runtime', { jsx, jsxs: jsx, Fragment: Symbol('Fragment') }],
    ['@/lib/auth', { getAccessToken: () => identity, downloadWithAuth: async () => { throw new Error('synthetic download unavailable') } }], ['@/components/ui/button', { Button: 'button' }],
    ...extraModules,
  ])
  const exports = {}
  compiled.runInNewContext({
    exports, module: { exports }, AbortController, URL, URLSearchParams, TextEncoder,
    HTMLInputElement: class HTMLInputElement {}, HTMLTextAreaElement: class HTMLTextAreaElement {},
    require(id) { assert.ok(modules.has(id), `Unexpected runtime import: ${id}`); return modules.get(id) },
    document: { activeElement: null }, window: { confirm: () => true },
    setTimeout(callback, delay) {
      assert.ok(Number.isFinite(delay) && delay >= 0)
      const id = ++timerId
      timers.set(id, { callback, at: clock + delay })
      return id
    },
    clearTimeout(id) { timers.delete(id) },
    fetch(url, options = {}) {
      return new Promise((resolveFetch, reject) => {
        const call = { url, options, method: options.method || 'GET', settled: false }
        function settle(callback, value) {
          assert.ok(!call.settled, 'Fetch already settled')
          call.settled = true; callback(value)
        }
        call.respond = (body = {}, status = 200) => settle(resolveFetch, {
          ok: status >= 200 && status < 300, status, json: async () => structuredClone(body),
        })
        call.reject = () => settle(reject, new Error('synthetic private network detail'))
        sent.push(call)
      })
    },
  })
  assert.equal(typeof exports[name], 'function')
  function render() {
    for (let iteration = 0; dirty || effects.length; iteration++) {
      assert.ok(iteration < 25, 'Effects did not settle')
      cursor = 0; dirty = false
      tree = exports[name](props)
      while (effects.length) effects.shift()()
    }
  }
  async function flush() { await nextTurn(); if (mounted) render() }
  function elements(node = tree) {
    if (!node || typeof node !== 'object') return []
    return [node, ...[node.props.children].flat(Infinity).filter(child => child && typeof child === 'object').flatMap(child => elements(child))]
  }
  function text(node = tree) {
    if (node === undefined || node === null || typeof node === 'boolean') return ''
    if (Array.isArray(node)) return node.map(child => child === undefined ? '' : text(child)).join(' ')
    return typeof node === 'object' ? node.props.children === undefined ? '' : text(node.props.children) : String(node)
  }
  function button(label) {
    const matches = elements().filter(element => element.type === 'button'
      && (element.props['aria-label'] || text(element)) === label)
    assert.equal(matches.length, 1, `Expected one button: ${label}`)
    return matches[0]
  }
  async function click(label) {
    const element = button(label)
    assert.ok(!element.props.disabled, `Disabled button: ${label}`)
    element.props.onClick(); render(); await flush()
  }
  function checkbox(label) {
    const matches = elements().filter(element => element.type === 'label' && text(element).includes(label))
      .flatMap(element => elements(element).filter(child => child.type === 'input' && child.props.type === 'checkbox'))
    assert.equal(matches.length, 1, `Expected one checkbox: ${label}`)
    return matches[0]
  }
  function unmount() {
    for (const slot of hooks) if (slot.kind === 'effect') { slot.cleanup?.(); slot.cleanup = undefined }
    mounted = false
    assert.equal(timers.size, 0, 'A polling/request timer leaked after unmount')
  }
  t.after(() => { if (mounted) unmount() })
  render()
  return {
    sent, flush, render, elements, text, button, click, checkbox, unmount, moduleExports: exports,
    replayEffects() {
      for (const slot of hooks) if (slot.kind === 'effect') { slot.cleanup?.(); slot.cleanup = undefined }
      for (const slot of hooks) if (slot.kind === 'effect') slot.cleanup = slot.effect()
      render()
    },
    timerCount: () => timers.size,
    rerender(overrides = {}) { props = { ...props, ...overrides }; dirty = true; render() },
    changeIdentity(value, rerender = true) { identity = value; if (rerender) { dirty = true; render() } },
    check(label, checked) { checkbox(label).props.onChange({ target: { checked } }); render() },
    advance(milliseconds = 1500) {
      clock += milliseconds
      for (let iteration = 0; iteration < 25; iteration++) {
        const due = [...timers].filter(([, timer]) => timer.at <= clock)
        if (!due.length) break
        for (const [id, timer] of due) { timers.delete(id); timer.callback() }
        assert.ok(iteration < 24, 'Timers did not settle')
      }
      render()
    },
  }
}

if (fileURLToPath(import.meta.url) === resolve(process.argv[1] || '')) {
  const compiled = await compileComponent('McpObservationPanel')
  const watch = (overrides = {}) => ({
    id: 'watch-a', asset_id: 'asset-a', state: 'running', created_at: 1, updated_at: 2, expires_at: 2000000000,
    protocol: '2026-07-28', honored: { tools_list_changed: true, resource_subscriptions: [] },
    resource_uris: [], event_count: 0, reconnects: 0, catalog_stale: false, error_code: null,
    resource_snapshots: [], catalog_snapshot: null, ...overrides,
  })
  const resource = { uri: 'synthetic://resource/one', name: '测试资源一' }
  const mount = (t, overrides = {}) => mountComponent(t, compiled, 'McpObservationPanel', {
    assetId: 'asset-a', personal: true, enabled: true, resources: [resource], ...overrides,
  })
  async function loaded(t, value = null, overrides = {}) {
    const panel = mount(t, overrides)
    panel.sent[0].respond({ watch: value, activities: [] }); await panel.flush()
    return panel
  }

  test('shared templates neither render controls nor start polling', t => {
    const panel = mount(t, { personal: false })
    assert.equal(panel.text(), '')
    assert.equal(panel.sent.length, 0)
    assert.equal(panel.timerCount(), 0)
  })
  test('loading a saved connection only reads observation and displays watch status and counts', async t => {
    const panel = await loaded(t, watch({ state: 'reconnecting', event_count: 7, reconnects: 2 }))
    assert.equal(panel.sent[0].url, '/api/extensions/mcp/asset-a/observation')
    assert.equal(panel.sent[0].options.cache, 'no-store')
    assert.equal(panel.sent.length, 1)
    assert.ok(panel.text().includes('正在重连'))
    assert.ok(panel.text().includes('7'))
    assert.ok(panel.text().includes('2'))
    assert.ok(panel.button('启动监听').props.disabled)
    assert.ok(!panel.button('停止监听').props.disabled)
  })
  test('the negotiated protocol and fully honored directory and resource scope are displayed explicitly', async t => {
    const panel = await loaded(t, watch({
      resource_uris: [resource.uri],
      honored: { tools_list_changed: true, resources_list_changed: true, prompts_list_changed: true, resource_subscriptions: [resource.uri] },
    }))
    assert.ok(panel.text().includes('实际协议'))
    assert.ok(panel.text().includes('2026-07-28'))
    assert.ok(panel.text().includes('已确认目录通知：工具目录、资源目录、提示目录'))
    assert.ok(panel.text().includes('已确认资源订阅：1 / 1'))
    const subscriptions = panel.elements().find(element => element.props['aria-label'] === '已确认资源订阅')
    assert.ok(subscriptions)
    assert.ok(panel.text(subscriptions).includes(resource.uri))
    assert.ok(!panel.text().includes('请求未完全兑现'))
    assert.ok(!panel.text().includes('周期核对只能发现持续变化'))
  })
  test('partial honoring identifies unconfirmed requested catalogs and resources without claiming complete support', async t => {
    const second = { uri: 'synthetic://resource/two', name: '测试资源二' }
    const panel = await loaded(t, watch({
      resource_uris: [resource.uri, second.uri],
      honored: { tools_list_changed: true, resources_list_changed: false, resource_subscriptions: [second.uri] },
    }), { resources: [resource, second] })
    assert.ok(panel.text().includes('已确认目录通知：工具目录'))
    assert.ok(panel.text().includes('已确认资源订阅：1 / 2'))
    assert.ok(panel.text().includes('请求未完全兑现：资源目录、提示目录、1 个所选资源未获确认'))
    const subscriptions = panel.elements().find(element => element.props['aria-label'] === '已确认资源订阅')
    assert.ok(panel.text(subscriptions).includes(second.uri))
    assert.ok(!panel.text(subscriptions).includes(resource.uri))
  })
  test('an empty honored response is distinct from a scope that has not yet been confirmed', async t => {
    const panel = await loaded(t, watch({ state: 'queued', protocol: null, honored: null }))
    assert.ok(panel.text().includes('尚未协商'))
    assert.ok(panel.text().includes('监听范围尚未确认'))
    assert.ok(!panel.text().includes('请求未完全兑现'))
    panel.advance(); panel.sent[1].respond({ watch: watch({ honored: {} }) }); await panel.flush()
    assert.ok(panel.text().includes('已确认目录通知：无'))
    assert.ok(panel.text().includes('请求未完全兑现：工具目录、资源目录、提示目录未获确认'))
    assert.ok(!panel.text().includes('监听范围尚未确认'))
  })
  test('legacy protocol shows independent ping and summary intervals and the transient-change limitation', async t => {
    const panel = await loaded(t, watch({ protocol: '2025-11-25' }))
    assert.ok(panel.text().includes('2025-11-25'))
    assert.ok(panel.text().includes('每 10 秒检查连接、每 30 秒核对摘要'))
    assert.ok(panel.text().includes('周期核对只能发现持续变化，不能保证瞬态变化零丢失'))
    assert.ok(panel.text().includes('请求未完全兑现'))
  })
  test('protocol and honored values stay literal text and future protocols are not labeled legacy', async t => {
    const markup = '<img src=x onerror=alert(1)>'
    const panel = await loaded(t, watch({ protocol: markup, resource_uris: [markup], honored: { resource_subscriptions: [markup] } }))
    assert.ok(panel.text().includes(markup))
    assert.ok(panel.elements().every(element => !element.props.dangerouslySetInnerHTML))
    assert.ok(!panel.elements().some(element => element.type === 'img'))
    panel.advance(); panel.sent[1].respond({ watch: watch({ protocol: '2027-01-01' }) }); await panel.flush()
    assert.ok(panel.text().includes('2027-01-01'))
    assert.ok(!panel.text().includes('周期核对只能发现持续变化'))
  })
  test('resource choices explicitly disclose reads and send only known URIs through the start API', async t => {
    const second = { uri: 'synthetic://resource/two', name: '测试资源二' }
    const panel = await loaded(t, null, { resources: [resource, second, resource] })
    assert.equal(panel.checkbox(resource.name).props.checked, false)
    assert.equal(panel.checkbox(second.name).props.checked, false)
    assert.ok(panel.text().includes('启动及变化时读取所选资源，仅保留摘要'))
    assert.ok(!panel.text().includes('不自动读取正文'))
    panel.check(resource.name, true); panel.check(second.name, true)
    assert.equal(panel.sent.length, 1)
    panel.rerender({ resources: [second] })
    await panel.click('启动监听')
    const call = panel.sent[1]
    assert.equal(call.method, 'POST')
    assert.deepEqual(JSON.parse(call.options.body), { resource_uris: [second.uri] })
    assert.ok(panel.sent.every(item => item.url.endsWith('/observation')))
  })
  test('at most eight URI selections can be submitted and a rejected ninth selection has a clear error', async t => {
    const resources = Array.from({ length: 9 }, (_, i) => ({ uri: `synthetic://resource/${i}`, name: `资源-${i}` }))
    const panel = await loaded(t, null, { resources })
    assert.ok(panel.text().includes('最多选择 8 个资源 URI'))
    for (const resource of resources.slice(0, 8)) panel.check(resource.name, true)
    panel.check(resources[8].name, true)
    assert.equal(panel.checkbox(resources[8].name).props.checked, false)
    assert.equal(panel.elements().filter(element => element.type === 'input' && element.props.checked).length, 8)
    assert.ok(panel.text().includes('最多选择 8 个资源 URI，请先取消一项'))
    panel.advance(); panel.sent[1].respond({ watch: null }); await panel.flush()
    assert.ok(panel.text().includes('最多选择 8 个资源 URI，请先取消一项'), 'Polling cannot erase a selection error')
    await panel.click('启动监听')
    assert.deepEqual(JSON.parse(panel.sent[2].options.body), { resource_uris: resources.slice(0, 8).map(resource => resource.uri) })
  })
  test('eight-URI enforcement handles events before a rerender and permits replacing a selected URI', async t => {
    const resources = Array.from({ length: 9 }, (_, i) => ({ uri: `synthetic://resource/${i}`, name: `资源-${i}` }))
    const panel = await loaded(t, null, { resources })
    const inputs = resources.map(resource => panel.checkbox(resource.name))
    for (const input of inputs) input.props.onChange({ target: { checked: true } })
    panel.render()
    assert.equal(panel.checkbox(resources[8].name).props.checked, false)
    assert.equal(panel.elements().filter(element => element.type === 'input' && element.props.checked).length, 8)
    panel.check(resources[0].name, false); panel.check(resources[8].name, true)
    assert.ok(!panel.text().includes('请先取消一项'))
    await panel.click('启动监听')
    assert.deepEqual(JSON.parse(panel.sent[1].options.body), { resource_uris: resources.slice(1).map(resource => resource.uri) })
  })
  test('start revalidates an oversized saved selection without silently dropping URIs', async t => {
    const resources = Array.from({ length: 9 }, (_, i) => ({ uri: `synthetic://resource/${i}`, name: `资源-${i}` }))
    const panel = await loaded(t, watch({ state: 'cancelled', resource_uris: resources.map(resource => resource.uri) }), { resources })
    await panel.click('启动监听')
    assert.equal(panel.sent.length, 1)
    assert.ok(panel.text().includes('最多选择 8 个资源 URI，请先取消一项'))
    panel.check(resources[0].name, false)
    await panel.click('启动监听')
    assert.deepEqual(JSON.parse(panel.sent[1].options.body), { resource_uris: resources.slice(1).map(resource => resource.uri) })
  })
  test('changing targets or identities clears URI choices and selection errors', async t => {
    const resources = Array.from({ length: 9 }, (_, i) => ({ uri: `synthetic://resource/${i}`, name: `资源-${i}` }))
    const panel = await loaded(t, null, { resources })
    for (const resource of resources) panel.check(resource.name, true)
    panel.rerender({ assetId: 'asset-b' })
    panel.sent[1].respond({ watch: null }); await panel.flush()
    assert.ok(!panel.text().includes('请先取消一项'))
    assert.equal(panel.elements().filter(element => element.type === 'input' && element.props.checked).length, 0)
    for (const resource of resources) panel.check(resource.name, true)
    panel.changeIdentity('synthetic-second-identity')
    panel.sent[2].respond({ watch: null }); await panel.flush()
    assert.ok(!panel.text().includes('请先取消一项'))
    assert.equal(panel.elements().filter(element => element.type === 'input' && element.props.checked).length, 0)
  })
  test('watch duration and per-person and global limits are visible before starting', async t => {
    const panel = await loaded(t)
    assert.ok(panel.text().includes('最多运行 15 分钟，离开此页后仍会继续，到期自动结束'))
    assert.ok(panel.text().includes('每人最多 2 个连接，全站最多 16 个'))
    assert.equal(panel.sent.length, 1)
  })
  test('selected resource snapshots show a short digest and update time, never content or unselected snapshots', async t => {
    const second = { uri: 'synthetic://resource/two', name: '测试资源二' }
    const panel = await loaded(t, watch({
      resource_uris: [resource.uri],
      resource_snapshots: [
        { uri: resource.uri, digest: 'a'.repeat(64), bytes: 123, updated_at: 1800000000, content: 'hidden resource body' },
        { uri: second.uri, digest: 'b'.repeat(64), bytes: 456, updated_at: 1800000001 },
      ],
      catalog_snapshot: { digest: 'c'.repeat(64), updated_at: 1800000000, tools: 1, resources: 2, resource_templates: 0, prompts: 0 },
    }), { resources: [resource, second] })
    assert.ok(panel.text().includes('a'.repeat(12)))
    assert.ok(!panel.text().includes('a'.repeat(64)))
    assert.ok(!panel.text().includes('b'.repeat(12)))
    assert.ok(!panel.text().includes('hidden resource body'))
    assert.equal(panel.elements().find(element => element.type === 'time').props.dateTime, new Date(1800000000 * 1000).toISOString())
    assert.equal(panel.sent.length, 1, 'Rendering snapshots must not trigger separate resource reads')
  })
  test('disabled observation returns a stable actionable message without exposing arbitrary 503 details', async t => {
    const panel = await loaded(t)
    await panel.click('启动监听')
    panel.sent[1].respond({ detail: '此部署未启用 MCP 监听' }, 503); await panel.flush()
    panel.sent[2].respond({ watch: null }); await panel.flush()
    assert.ok(panel.text().includes('此部署未启用 MCP 监听，请联系管理员'))
    assert.ok(!panel.button('启动监听').props.disabled)
    await panel.click('启动监听')
    panel.sent[3].respond({ detail: 'synthetic private storage path' }, 503); await panel.flush()
    assert.ok(panel.text().includes('启动监听失败'))
    assert.ok(!panel.text().includes('private storage path'))
  })
  test('a start without resource choices sends an empty list and duplicate clicks send once', async t => {
    const panel = await loaded(t)
    const start = panel.button('启动监听')
    start.props.onClick(); start.props.onClick(); panel.render()
    assert.equal(panel.sent.length, 2)
    assert.deepEqual(JSON.parse(panel.sent[1].options.body), { resource_uris: [] })
    panel.sent[1].respond({ watch: watch() }); await panel.flush()
    assert.ok(panel.text().includes('监听中'))
    assert.equal(panel.sent[2].method, 'GET')
  })
  test('stopping carries the rendered watch ID and a stale stop handler cannot target its replacement', async t => {
    const panel = await loaded(t, watch())
    const oldStop = panel.button('停止监听')
    panel.advance(); panel.sent[1].respond({ watch: watch({ id: 'watch-b' }) }); await panel.flush()
    oldStop.props.onClick(); await panel.flush()
    assert.equal(panel.sent.length, 2)
    await panel.click('停止监听')
    assert.equal(panel.sent[2].url, '/api/extensions/mcp/asset-a/observation/stop')
    assert.deepEqual(JSON.parse(panel.sent[2].options.body), { watch_id: 'watch-b' })
  })
  test('an old stop response cannot overwrite a new watch discovered while stopping', async t => {
    const panel = await loaded(t, watch())
    await panel.click('停止监听')
    const stop = panel.sent[1]
    panel.advance(); panel.sent[2].respond({ watch: watch({ id: 'watch-b', event_count: 9 }) }); await panel.flush()
    stop.respond({ watch: watch({ state: 'cancelled' }) }); await panel.flush()
    assert.ok(panel.text().includes('监听中'))
    assert.ok(panel.text().includes('9'))
    await panel.click('停止监听')
    assert.deepEqual(JSON.parse(panel.sent.at(-1).options.body), { watch_id: 'watch-b' })
  })
  test('late polls and stale snapshots cannot revive a successfully stopped watch', async t => {
    const panel = await loaded(t, watch())
    panel.advance(); const oldPoll = panel.sent[1]
    await panel.click('停止监听')
    assert.ok(oldPoll.options.signal.aborted)
    panel.sent[2].respond({ watch: watch({ state: 'cancelled' }) }); await panel.flush()
    panel.sent[3].respond({ watch: watch() }); await panel.flush()
    oldPoll.respond({ watch: watch() }); await panel.flush()
    assert.ok(panel.text().includes('已停止'))
    assert.ok(panel.button('停止监听').props.disabled)
    assert.equal(panel.timerCount(), 1)
  })
  test('target changes abort the old poll and fence its late response', async t => {
    const panel = mount(t)
    const old = panel.sent[0]
    panel.rerender({ assetId: 'asset-b' })
    assert.ok(old.options.signal.aborted)
    panel.sent[1].respond({ watch: watch({ asset_id: 'asset-b', id: 'watch-b', event_count: 5 }) }); await panel.flush()
    old.respond({ watch: watch({ event_count: 99 }) }); await panel.flush()
    assert.ok(!panel.text().includes('99'))
    await panel.click('停止监听')
    assert.equal(panel.sent.at(-1).url, '/api/extensions/mcp/asset-b/observation/stop')
  })
  test('old-target mutations cannot clear the new target busy state or refresh it', async t => {
    const panel = await loaded(t)
    await panel.click('启动监听'); const old = panel.sent[1]
    panel.rerender({ assetId: 'asset-b' })
    panel.sent[2].respond({ watch: null }); await panel.flush()
    await panel.click('启动监听')
    const count = panel.sent.length
    old.respond({ watch: watch() }); await panel.flush()
    assert.equal(panel.sent.length, count)
    assert.ok(panel.button('正在启动…').props.disabled)
  })
  test('identity changes abort mutations and reject old responses even before a rerender', async t => {
    const panel = await loaded(t)
    await panel.click('启动监听'); const old = panel.sent[1]
    panel.changeIdentity('synthetic-second-identity', false)
    old.respond({ watch: watch() }); await panel.flush()
    assert.equal(panel.sent.length, 2)
    assert.ok(!panel.text().includes('监听中'))
    panel.rerender()
    assert.ok(old.options.signal.aborted)
    assert.equal(panel.sent[2].options.headers.Authorization, 'Bearer synthetic-second-identity')
  })
  test('network failure retains counts and a successful retry clears the error and resumes polling', async t => {
    const panel = await loaded(t, watch({ event_count: 6 }))
    panel.advance(); panel.sent[1].reject(); await panel.flush()
    assert.ok(panel.text().includes('6'))
    assert.ok(panel.text().includes('监听状态暂时无法同步'))
    assert.ok(!panel.text().includes('private network detail'))
    panel.advance(); panel.sent[2].respond({ watch: watch({ event_count: 7 }) }); await panel.flush()
    assert.ok(!panel.text().includes('监听状态暂时无法同步'))
    assert.equal(panel.timerCount(), 1)
  })
  for (const action of ['start', 'stop']) {
    test(`failed ${action} releases busy and permits an explicit retry`, async t => {
      const panel = await loaded(t, action === 'stop' ? watch() : null)
      const label = action === 'stop' ? '停止监听' : '启动监听'
      await panel.click(label)
      panel.sent[1].respond({ detail: 'synthetic private remote text' }, 500); await panel.flush()
      assert.ok(!panel.button(label).props.disabled)
      assert.ok(panel.text().includes(action === 'stop' ? '停止监听失败' : '启动监听失败'))
      assert.ok(!panel.text().includes('private remote text'))
      await panel.click(label)
      assert.equal(panel.sent.at(-1).method, 'POST')
    })
  }
  for (const status of [401, 403]) {
    test(`HTTP ${status} stops timers and can recover only through an explicit retry`, async t => {
      const panel = await loaded(t, watch())
      panel.advance(); panel.sent[1].respond({}, status); await panel.flush()
      assert.equal(panel.timerCount(), 0)
      panel.advance(10000); assert.equal(panel.sent.length, 2)
      await panel.click('重新读取状态')
      panel.sent[2].respond({ watch: null }); await panel.flush()
      assert.ok(!panel.button('启动监听').props.disabled)
      assert.equal(panel.timerCount(), 1)
    })
    test(`HTTP ${status} during start also stops polling`, async t => {
      const panel = await loaded(t)
      await panel.click('启动监听')
      panel.sent[1].respond({}, status); await panel.flush()
      assert.equal(panel.timerCount(), 0)
      panel.advance(10000); assert.equal(panel.sent.length, 2)
    })
  }
  test('catalog changes notify without fetching catalogs, changing selections or interpreting markup', async t => {
    let stale = 0
    const markup = '<img src=x onerror=alert(1)> **resource**'
    const panel = await loaded(t, null, { resources: [{ ...resource, name: markup }], onCatalogStale: () => { stale++ } })
    panel.check(markup, true)
    panel.advance(); panel.sent[1].respond({ watch: watch({ catalog_stale: true, state: 'failed' }) }); await panel.flush()
    assert.equal(stale, 1)
    assert.ok(panel.checkbox(markup).props.checked)
    assert.ok(panel.text().includes('重新审核工具权限'))
    assert.ok(panel.elements().every(element => !element.props.dangerouslySetInnerHTML))
    assert.ok(!panel.elements().some(element => element.type === 'img'))
    assert.ok(panel.sent.every(call => call.url.endsWith('/observation')))
  })
  test('unmount aborts reads and mutations and fences late completions', async t => {
    const panel = await loaded(t)
    await panel.click('启动监听')
    const mutation = panel.sent[1]
    panel.advance(); const poll = panel.sent[2]
    panel.unmount()
    assert.ok(mutation.options.signal.aborted)
    assert.ok(poll.options.signal.aborted)
    mutation.respond({ watch: watch() }); poll.respond({ watch: watch() }); await panel.flush()
  })

  const manager = await compileComponent('ExtensionManagerDialog')
  test('opening diagnostics in the real manager cannot discard unsaved connection and tool policy drafts', async t => {
    const asset = { id: 'asset-a', kind: 'mcp', name: 'Synthetic', visibility: 'personal', version: 1, enabled: true,
      config: { transport: 'streamable-http', url: 'https://synthetic.invalid/mcp', auth_type: 'none', mode: 'auto' }, owned: true, credentials: {} }
    const panel = mountComponent(t, manager, 'ExtensionManagerDialog', { initialTab: 'mcp', botId: 'bot-a', initialConnection: 'asset-a', onClose: () => {} }, [
      ['react-dom', { createPortal: value => value }], ['lucide-react', { X: 'X', Loader2: 'Loader2' }],
      ['./SkillReviewPanel', { SkillReviewPanel: 'SkillReviewPanel', VersionDiffView: 'VersionDiffView' }],
      ['./McpObservationPanel', { McpObservationPanel: 'McpObservationPanel' }],
      ['./McpCapacityPanel', { McpCapacityPanel: 'McpCapacityPanel' }],
      ['./ExtensionMarketPanel', { ExtensionMarketPanel: 'ExtensionMarketPanel' }],
    ])
    panel.sent[0].respond({ assets: [asset], secrets_available: true, mcp_access: { allowed: true, reason: '' }, can_manage_templates: true }); await panel.flush()
    for (const call of panel.sent.filter(call => !call.settled)) {
      if (call.url.endsWith('/catalog')) call.respond({ stale: false, catalog: { tools: [{ name: 'synthetic-tool', policy: { enabled: false } }], resources: [resource], prompts: [] } })
      else if (call.url.endsWith('/bindings')) call.respond({ personal: [], templates: [] })
      else if (call.url.includes('/jobs?active_only=true')) call.respond({ jobs: [], next_cursor: null })
      else if (call.url.endsWith('/storage')) call.respond({ personal: {}, limits: {} })
      else assert.fail(`Unexpected route: ${call.url}`)
    }
    await panel.flush()
    const advanced = panel.elements().find(element => element.props['aria-label'] === 'MCP 高级配置 JSON')
    assert.ok(advanced)
    advanced.props.onChange({ target: { value: '{"call_timeout": 123}' } }); panel.render()
    const toolList = () => panel.elements().find(element => element.type === 'McpToolList').props
    toolList().onPolicyChange('synthetic-tool', { enabled: true }); panel.render()
    const count = panel.sent.length
    await panel.click('MCP 诊断')
    const confirmation = panel.elements().find(element => element.type === 'ConfirmationDialog')
    assert.ok(confirmation)
    confirmation.props.onCancel(); panel.render()
    assert.ok(!panel.elements().some(element => ['McpCapacityPanel', 'McpObservationPanel'].includes(element.type)))
    assert.equal(panel.elements().find(element => element.props['aria-label'] === 'MCP 高级配置 JSON').props.value, '{"call_timeout": 123}')
    assert.equal(panel.sent.length, count, 'Cancelling navigation must neither sync a catalog nor save the draft')
    assert.equal(toolList().tools[0].policy.enabled, true, 'The unsaved tool permission must remain checked')
  })
}
