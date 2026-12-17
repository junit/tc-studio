/** Actual TSX in memory, with controlled hooks, promises and time; no browser or live service. */
import assert from 'node:assert/strict'
import test from 'node:test'
import { setImmediate as nextTurn } from 'node:timers/promises'
import { readFile } from 'node:fs/promises'
import vm from 'node:vm'
import { build } from 'vite'
import { Marked, marked } from 'marked'
import hljs from 'highlight.js'
import bash from 'highlight.js/lib/languages/bash'
import css from 'highlight.js/lib/languages/css'
import javascript from 'highlight.js/lib/languages/javascript'
import json from 'highlight.js/lib/languages/json'
import markdown from 'highlight.js/lib/languages/markdown'
import python from 'highlight.js/lib/languages/python'
import sql from 'highlight.js/lib/languages/sql'
import typescript from 'highlight.js/lib/languages/typescript'
import xml from 'highlight.js/lib/languages/xml'
import yaml from 'highlight.js/lib/languages/yaml'
import { compileComponent } from '../scripts/test-mcp-observation.mjs'
import * as questionHelpers from '../src/lib/agent-questions.ts'

const compiled = Object.fromEntries(await Promise.all([
  'McpInputInbox', 'McpActivityInbox', 'McpObservationPanel', 'ExtensionManagerDialog',
  'ConsentGateCard', 'drawer/AgentSkillsTab', 'drawer/AgentGuidelinesTab', '../../common/MarkdownView',
  'McpInputCard', 'SkillReviewPanel', '../../common/ConfirmationDialog', 'McpRuntimeVersionsPanel',
].map(async name => [name.split('/').at(-1), await compileComponent(name)])))

let instance = 0
function mount(t, name, initialProps, { clipboard = { writeText: async () => {} }, script = compiled[name] } = {}) {
  const componentId = ++instance
  const hooks = [], effects = [], sent = [], timers = new Map()
  let cursor = 0, dirty = true, mounted = true, tree, clock = 0, timerId = 0
  let props = initialProps
  function hook(kind, initialize) {
    const index = cursor++
    if (!hooks[index]) hooks[index] = { kind, ...initialize() }
    assert.equal(hooks[index].kind, kind)
    return hooks[index]
  }
  const react = {
    useState(initial) {
      const slot = hook('state', () => ({ value: typeof initial === 'function' ? initial() : initial }))
      return [slot.value, update => {
        assert.ok(mounted, 'Unmounted component received a state update')
        const next = typeof update === 'function' ? update(slot.value) : update
        if (!Object.is(next, slot.value)) { slot.value = next; dirty = true }
      }]
    },
    useRef(initial) { return hook('ref', () => ({ current: initial })) },
    memo(component) { return component },
    useId() { return hook('id', () => ({ value: `review-${componentId}-${cursor}` })).value },
    useMemo(factory, dependencies) {
      const slot = hook('memo', () => ({ dependencies: undefined, value: undefined }))
      if (!slot.dependencies || dependencies.some((value, i) => !Object.is(value, slot.dependencies[i]))) {
        slot.dependencies = dependencies.slice(); slot.value = factory()
      }
      return slot.value
    },
    useEffect(effect, dependencies) {
      const slot = hook('effect', () => ({ dependencies: undefined, cleanup: undefined }))
      if (!dependencies || !slot.dependencies || dependencies.some((value, i) => !Object.is(value, slot.dependencies[i]))) {
        slot.dependencies = dependencies?.slice()
        effects.push(() => { slot.cleanup?.(); slot.cleanup = effect() })
      }
    },
  }
  const jsx = (type, props, key) => ({ type, props: props || {}, key })
  const childModules = Object.fromEntries(['McpInputCard', 'McpObservationPanel', 'McpCapacityPanel', 'ExtensionMarketPanel', 'ExtensionHistoryPanel', 'McpToolList', 'McpPackageInstallPanel', 'SkillPackagePanel', 'McpAgentToolsPanel', 'McpRuntimeVersionsPanel', 'McpConfigImportPanel']
    .map(name => [`./${name}`, { [name]: name }]))
  const highlightLanguageDefinitions = { bash, css, javascript, json, markdown, python, sql, typescript, xml, yaml }
  const highlightLanguageModules = Object.fromEntries(
    Object.entries(highlightLanguageDefinitions)
      .map(([name, definition]) => [`highlight.js/lib/languages/${name}`, { default: definition }])
  )
  const modules = {
    react, 'react/jsx-runtime': { jsx, jsxs: jsx, Fragment: 'Fragment' },
    'react-dom': { createPortal: value => value },
    'lucide-react': new Proxy({}, { get: (_, key) => String(key) }),
    '@/lib/auth': { getAccessToken: () => 'review-identity' },
    '@/lib/clipboard': {
      copyText: async (text) => {
        if (!text) return false
        try {
          await clipboard.writeText(text)
          return true
        } catch {
          return false
        }
      },
    },
    '@/components/common/LazyBoundary': {
      LazyBoundary: ({ children }) => children,
      lazyComponent: () => () => null,
    },
    '@/components/ui/button': { Button: 'button' }, '@/components/ui/badge': { Badge: 'Badge' },
    '@/components/common/CodeEditor': { CodeEditor: 'CodeEditor' },
    './ScriptSkillEditor': { ScriptSkillDirectTest: 'ScriptSkillDirectTest' },
    '@/components/common/MarkdownEditor': { MarkdownEditor: 'MarkdownEditor' },
    '@/components/common/ConfirmationDialog': { ConfirmationDialog: 'ConfirmationDialog' },
    '@/components/common/dialogStyles': { dialogStyles: {} },
    '@/components/agent/EChartsViewer': { EChartsViewer: 'EChartsViewer' },
    marked: { Marked, marked },
    'highlight.js/lib/core': hljs,
    ...highlightLanguageModules,
    'highlight.js/styles/atom-one-dark.css': {},
    ...childModules,
  }
  const exports = {}
  script.runInNewContext({
    exports, module: { exports }, AbortController, URL, URLSearchParams, TextEncoder,
    require(id) { assert.ok(id in modules, `Unexpected import ${id}`); return modules[id] },
    navigator: { clipboard }, document: { activeElement: null }, window: {}, console,
    setTimeout(callback, delay) { const id = ++timerId; timers.set(id, { callback, at: clock + delay }); return id },
    clearTimeout(id) { timers.delete(id) },
    fetch(url, options = {}) {
      return new Promise((resolve, reject) => {
        const call = { url, options, method: options.method || 'GET', settled: false }
        const finish = (callback, value) => {
          if (call.settled) return
          call.settled = true; callback(value)
        }
        call.respond = (body = {}, status = 200) => finish(resolve, { ok: status >= 200 && status < 300, status, json: async () => structuredClone(body) })
        call.reject = () => finish(reject, new Error('测试网络故障'))
        options.signal?.addEventListener('abort', () => finish(reject, new DOMException('Aborted', 'AbortError')), { once: true })
        sent.push(call)
      })
    },
  })
  function render() {
    for (let i = 0; dirty || effects.length; i++) {
      assert.ok(i < 30, 'Effects did not settle')
      cursor = 0; dirty = false; tree = exports[name](props)
      while (effects.length) effects.shift()()
    }
  }
  const elements = (node = tree) => !node || typeof node !== 'object' ? [] : [node, ...[node.props.children].flat(Infinity).filter(child => child && typeof child === 'object').flatMap(child => elements(child))]
  const text = (node = tree) => node == null || typeof node === 'boolean' ? '' : Array.isArray(node) ? node.map(child => text(child ?? null)).join(' ') : typeof node === 'object' ? text(node.props.children ?? null) : String(node)
  const flush = async () => { await nextTurn(); if (mounted) render() }
  const button = label => {
    const matches = elements().filter(node => node.type === 'button' && (node.props['aria-label'] || node.props.title || text(node)).replace(/\s/g, '') === label.replace(/\s/g, ''))
    assert.equal(matches.length, 1, `Expected button ${label}`)
    return matches[0]
  }
  function unmount() {
    for (const slot of hooks) if (slot.kind === 'effect') slot.cleanup?.()
    mounted = false
    assert.equal(timers.size, 0, 'Timers leaked after unmount')
  }
  t.after(() => { if (mounted) unmount() })
  render()
  return {
    sent, elements, text, flush, render, button, unmount,
    async click(label) { const result = button(label).props.onClick({ stopPropagation() {} }); render(); await flush(); return result },
    rerender(value) { props = { ...props, ...value }; dirty = true; render() },
    async advance(ms) {
      clock += ms
      for (const [id, timer] of [...timers]) if (timer.at <= clock && timers.has(id)) { timers.delete(id); timer.callback() }
      await flush()
    },
  }
}

const activity = { id: 'activity-1', asset_id: 'asset-1', asset_name: '测试连接', kind: 'tool', name: '测试工具', bot_id: 'bot-1', run_id: 'run-1', state: 'running', progress: null, total: null, created_at: 1, updated_at: 1 }

test('L-23 initial input synchronization failures are visible with no pending cards', async t => {
  const panel = mount(t, 'McpInputInbox', { botId: 'bot-1' })
  panel.sent[0].reject(); await panel.flush()
  assert.ok(panel.text().includes('测试网络故障'))
})

for (const [name, props, response] of [
  ['McpInputInbox', { botId: 'bot-1' }, { requests: [] }],
  ['McpActivityInbox', { botId: 'bot-1', runId: 'run-1' }, { activities: [activity] }],
  ['McpObservationPanel', { assetId: 'asset-1', personal: true, resources: [] }, { watch: null }],
]) {
  test(`L-23 ${name} aborts a stalled poll, reports the failure and resumes`, async t => {
    const panel = mount(t, name, props)
    const stalled = panel.sent[0]
    await panel.advance(10000)
    assert.ok(stalled.options.signal.aborted)
    assert.ok(/超时|无法同步/.test(panel.text()))
    await panel.advance(1500)
    assert.equal(panel.sent.length, 2)
    panel.sent[1].respond(response); await panel.flush()
    assert.ok(!/超时|无法同步/.test(panel.text()))
  })
}

const managerModules = { botId: 'bot-1', onClose() {} }
async function manager(t, kind = 'mcp', jobs = [], overrides = {}) {
  let asset = { id: 'asset-1', kind, name: '测试连接', visibility: 'personal', version: 1, enabled: true, owned: true, credentials: {}, config: { transport: 'streamable-http', url: 'https://service.invalid/mcp', auth_type: 'client-credentials', oauth_issuer: 'https://issuer.invalid', client_id: 'client' }, ...overrides }
  let assets = [asset], page = { jobs, next_cursor: null }
  const panel = mount(t, 'ExtensionManagerDialog', { ...managerModules, initialConnection: asset.id })
  async function settle(renderEachRound = true) {
    for (let i = 0; i < 8; i++) {
      for (const call of panel.sent.filter(call => !call.settled && (call.method === 'GET' || call.url.endsWith('/catalog/refresh')))) {
        if (call.url === '/api/extensions') call.respond({ assets, secrets_available: true, can_manage_templates: false, mcp_access: { allowed: true, reason: '' } })
        else if (call.url.endsWith('/bindings')) call.respond({ personal: [], templates: [] })
        else if (call.url.includes('/jobs?')) call.respond(page)
        else if (call.url.endsWith('/storage')) call.respond({ personal: {}, limits: {} })
        else if (call.url.endsWith('/catalog') || call.url.endsWith('/catalog/refresh')) call.respond({ stale: false, catalog: { tools: [], prompts: [], resources: [] } })
        else if (call.url.endsWith('/oauth/status')) call.respond({ asset_version: asset.version, authorized: true, expires_at: null, remote_revocation: null })
        else if (call.url.endsWith('/versions')) call.respond({ versions: [] })
        else if (call.url.endsWith('/runtimes')) call.respond({ profiles: [], container_enabled: false })
        else assert.fail(`Unexpected read ${call.url}`)
      }
      if (renderEachRound) await panel.flush()
      else await nextTurn()
    }
    await panel.flush()
  }
  await settle()
  return { panel, settle, setPage(value) { page = value }, setAssets(value) { assets = value }, saved(config) { asset = { ...asset, config, version: 2 }; assets = [asset]; return asset } }
}

test('L-23 saving and connecting has one authoritative catalog read and one authorization refresh', async t => {
  const ctx = await manager(t)
  const { panel } = ctx
  await panel.click('连接设置')
  const field = panel.elements().find(node => node.props['aria-label'] === 'MCP 授权服务器 issuer')
  field.props.onChange({ target: { value: 'https://updated.invalid' } }); panel.render()
  const start = panel.sent.length
  void panel.click('保存并连接'); await panel.flush()
  const save = panel.sent.find(call => !call.settled && call.method === 'PUT')
  save.respond(ctx.saved(JSON.parse(save.options.body).config)); await panel.flush(); await ctx.settle()
  const calls = panel.sent.slice(start)
  assert.equal(calls.filter(call => call.url.endsWith('/catalog/refresh')).length, 1)
  assert.equal(calls.filter(call => call.url.endsWith('/catalog')).length, 0)
  assert.equal(calls.filter(call => call.url.endsWith('/oauth/status')).length, 1)
  assert.ok(panel.text().includes('已连接'))
})

test('F-SPEC-01 package links change one binding and adopt the server lists', async t => {
  const ctx = await manager(t, 'skill_package', [], { visibility: 'shared', install: { version_id: 'v1' } })
  const { panel } = ctx
  const links = (personal, templates) => ({ saved: true, personal, templates })
  const write = start => {
    const calls = panel.sent.slice(start).filter(call => !call.settled && call.method !== 'GET')
    assert.equal(calls.length, 1)
    assert.equal(calls[0].options.body, undefined)
    return calls[0]
  }
  let start = panel.sent.length
  void panel.click('关联到当前智能体'); await panel.flush()
  let call = write(start)
  assert.deepEqual([call.method, call.url], ['PUT', '/api/extensions/bots/bot-1/bindings/asset-1'])
  call.respond(links(['asset-1', 'other-tab-asset'], ['other-template'])); await panel.flush()
  assert.ok(panel.text().includes('已关联当前智能体'))
  start = panel.sent.length
  void panel.click('取消个人关联'); await panel.flush()
  call = write(start)
  assert.deepEqual([call.method, call.url], ['DELETE', '/api/extensions/bots/bot-1/bindings/asset-1'])
  call.respond(links(['other-tab-asset'], ['other-template'])); await panel.flush()
  assert.ok(panel.text().includes('尚未关联当前智能体'))
})
test('F-SPEC-02 a stale runtime read cannot revive validation after verify starts', async t => {
  const calls = []
  const request = (url, options = {}) => new Promise(resolve => calls.push({ url, method: options.method || 'GET', resolve }))
  const pkg = { registry_type: 'npm', identifier: 'runtime', version: '1.0.0', entrypoint: 'server.js', arguments: [], secret_env_names: [] }
  const state = (validated, tools) => ({ asset_version: 1, package: pkg, resolved_version: '1.0.0', versions: [{ id: 'candidate', package: { ...pkg, version: '2.0.0' }, resolved_version: '2.0.0', state: 'ready', current: false, validated, tools }] })
  const panel = mount(t, 'McpRuntimeVersionsPanel', { assetId: 'asset-1', name: 'runtime', version: 1, disabled: false, currentTools: [], request,
    run: async (_label, action) => { await action() }, onChanged: async () => {}, onDraftChange() {} })
  const answer = async (call, value) => { call.done = true; call.resolve(value); await panel.flush() }
  const respondReads = async value => {
    for (const call of calls.filter(call => call.method === 'GET' && !call.done)) await answer(call, call.url === '/mcp/installations' ? { items: [] } : value)
  }
  const previous = state(true, [{ name: 'previous_tool', schema_digest: 'a' }])
  await respondReads(previous)
  assert.ok(panel.text().includes('验证通过'))
  panel.rerender({ version: 2 })
  assert.equal(calls.filter(call => call.method === 'GET' && !call.done).length, 2)
  void panel.click('验证连接与工具'); await panel.flush()
  assert.ok(!panel.text().includes('验证通过'))
  await respondReads(previous)
  assert.ok(!panel.text().includes('验证通过'), 'stale read revived the previous validation')
  await answer(calls.find(call => call.url.endsWith('/validate')), state(true, [{ name: 'fresh_tool', schema_digest: 'b' }]))
  assert.ok(panel.text().includes('验证通过') && panel.text().includes('fresh_tool'))
  assert.ok(!panel.text().includes('previous_tool'))
})
test('F-SPEC-03 a failed cancel error clears once that activity stops running', async t => {
  const panel = mount(t, 'McpActivityInbox', { botId: 'bot-1', runId: 'run-1' })
  panel.sent[0].respond({ activities: [activity] }); await panel.flush()
  void panel.click('取消 测试工具'); await panel.flush()
  panel.sent.find(call => call.method === 'POST').respond({ detail: 'already finished' }, 409); await panel.flush()
  assert.ok(panel.text().includes('取消活动失败'))
  const poll = panel.sent.filter(call => !call.settled && call.method === 'GET').at(-1)
  poll.respond({ activities: [{ ...activity, state: 'succeeded', updated_at: 2 }] }); await panel.flush()
  assert.equal(panel.text(), '')
})
test('L-23 completed background imports refresh assets while preserving the current draft', async t => {
  const pending = { id: 'job-1', operation: 'import', state: 'running', asset_id: null, asset_name: '待导入', can_resume: false, can_cancel: true }
  const ctx = await manager(t, 'skill_package', [pending])
  const { panel } = ctx
  await panel.click('新建技能包')
  const editor = panel.elements().find(node => node.type === 'MarkdownEditor')
  editor.props.onChange('未保存的技能草稿'); panel.render()
  ctx.setAssets([{ id: 'new-skill', kind: 'skill_package', name: '刚完成的技能', config: {}, credentials: {}, owned: true, enabled: true, visibility: 'personal', version: 1 }])
  ctx.setPage({ jobs: [], next_cursor: null })
  await panel.advance(2500); await ctx.settle()
  assert.ok(panel.text().includes('刚完成的技能'))
  assert.equal(panel.elements().find(node => node.type === 'MarkdownEditor').props.value, '未保存的技能草稿')
})

test('L-23 batched React rendering cannot restart detail reads after save and connect completes', async t => {
  const ctx = await manager(t)
  const { panel } = ctx
  await panel.click('连接设置')
  panel.elements().find(node => node.props['aria-label'] === 'MCP 授权服务器 issuer').props.onChange({ target: { value: 'https://updated.invalid' } }); panel.render()
  const start = panel.sent.length
  panel.button('保存并连接').props.onClick()
  const save = panel.sent.find(call => !call.settled && call.method === 'PUT')
  save.respond(ctx.saved(JSON.parse(save.options.body).config))
  await ctx.settle(false)
  assert.equal(panel.sent.slice(start).filter(call => call.url.endsWith('/catalog')).length, 0)
  assert.equal(panel.sent.slice(start).filter(call => call.url.endsWith('/oauth/status')).length, 1)
  assert.ok(panel.text().includes('已连接'))
})

test('L-23 saving interactive OAuth exposes the authorization link without redundant detail requests', async t => {
  const ctx = await manager(t)
  const { panel } = ctx
  await panel.click('连接设置')
  panel.elements().find(node => node.props['aria-label'] === '认证方式').props.onChange({ target: { value: 'oauth' } }); panel.render()
  const start = panel.sent.length
  void panel.click('保存并连接'); await panel.flush()
  const save = panel.sent.find(call => !call.settled && call.method === 'PUT')
  save.respond(ctx.saved(JSON.parse(save.options.body).config)); await panel.flush(); await ctx.settle()
  const authorize = panel.sent.find(call => !call.settled && call.url.endsWith('/oauth/authorize'))
  assert.ok(authorize)
  authorize.respond({ authorization_url: 'https://issuer.invalid/authorize?state=synthetic' }); await panel.flush()
  assert.ok(panel.elements().some(node => node.type === 'a' && node.props.href === 'https://issuer.invalid/authorize?state=synthetic'))
  assert.equal(panel.sent.slice(start).filter(call => call.url.endsWith('/catalog') || call.url.endsWith('/oauth/status')).length, 0)
})

test('MCP association is explicit beside deletion and connection save does not bind the agent', async t => {
  const source = await readFile(new URL('../src/components/panels/agent/ExtensionManagerDialog.tsx', import.meta.url), 'utf8')
  const association = source.indexOf('aria-label="当前智能体关联"')
  const deletion = source.indexOf('删除后将移除此扩展及其关联')
  assert.ok(association >= 0 && deletion > association)
  assert.ok(source.includes('保存连接只保存连接定义和工具目录；关联智能体需要在这里明确保存。'))
  assert.equal(source.includes('const useAction = tab === \'mcp\''), false)
})

test('L-23 a failed asset refresh after import completion is retried without resetting the draft', async t => {
  const pending = { id: 'job-1', operation: 'import', state: 'running', can_resume: false, can_cancel: true }
  const ctx = await manager(t, 'skill_package', [pending])
  const { panel } = ctx
  await panel.click('新建技能包')
  panel.elements().find(node => node.type === 'MarkdownEditor').props.onChange('保留草稿'); panel.render()
  ctx.setPage({ jobs: [], next_cursor: null })
  await panel.advance(2500)
  panel.sent.find(call => !call.settled && call.url.includes('/jobs?')).respond({ jobs: [], next_cursor: null }); await panel.flush()
  panel.sent.find(call => !call.settled && call.url === '/api/extensions').respond({ detail: '列表暂不可用' }, 503); await panel.flush()
  ctx.setAssets([{ id: 'new-skill', kind: 'skill_package', name: '恢复后的技能', config: {}, credentials: {}, owned: true, enabled: true, visibility: 'personal', version: 1 }])
  await panel.advance(2500); await ctx.settle()
  assert.ok(panel.text().includes('恢复后的技能'))
  assert.equal(panel.elements().find(node => node.type === 'MarkdownEditor').props.value, '保留草稿')
})

test('F-12 passive skill Markdown emits inert images and chart code', t => {
  const panel = mount(t, 'MarkdownView', { passive: true, content: '![tracker](https://remote.invalid/pixel)\n\n<img src="https://remote.invalid/raw">\n\n```echarts\n{"title":{"text":"test"}}\n```' })
  assert.equal(panel.elements().filter(node => node.type === 'EChartsViewer').length, 0)
  const html = panel.elements().find(node => typeof node.type === 'function' && node.props.html !== undefined)?.props.html
  assert.ok(html?.includes('[图片：tracker'))
  assert.ok(!/<img|<script|<iframe/.test(html))
})

for (const name of ['MarkdownView', 'ConsentGateCard']) {
  const props = name === 'MarkdownView' ? { content: '待复制正文', copyable: true } : { approval: { approval_id: 'approval-1', api_path: 'delete', payload: { id: 'one' } }, onDecide() {} }
  async function showCopy(panel) {
    if (name === 'ConsentGateCard') await panel.click('查看待发送的 API 请求参数 (JSON Payload)')
  }
  const copyLabel = name === 'MarkdownView' ? '复制' : '复制参数 JSON'
  test(`L-24 ${name} handles clipboard rejection without claiming success`, async t => {
    const panel = mount(t, name, props, { clipboard: { writeText: async () => { throw new Error('denied') } } })
    await showCopy(panel); await panel.click(copyLabel)
    assert.ok(!panel.text().includes('已复制'))
    assert.ok(panel.text().includes('复制失败'))
  })
  test(`L-24 ${name} confirms copying only after the write resolves and clears its timer`, async t => {
    let resolve
    const promise = new Promise(done => { resolve = done })
    const panel = mount(t, name, props, { clipboard: { writeText: () => promise } })
    await showCopy(panel)
    panel.button(copyLabel).props.onClick({ stopPropagation() {} }); panel.render()
    assert.ok(!panel.text().includes('已复制'))
    resolve(); await panel.flush()
    if (name === 'MarkdownView') assert.ok(panel.text().includes('已复制'))
    else assert.ok(panel.elements().some(node => node.type === 'Check'))
    panel.unmount()
  })
  test(`L-24 ${name} ignores a clipboard completion after unmount`, async t => {
    let resolve
    const promise = new Promise(done => { resolve = done })
    const panel = mount(t, name, props, { clipboard: { writeText: () => promise } })
    await showCopy(panel)
    panel.button(copyLabel).props.onClick({ stopPropagation() {} }); panel.render()
    panel.unmount(); resolve(); await panel.flush()
  })
}

test('ConsentGateCard keeps actions enabled in suspended state and locks expired state', async t => {
  const decided: string[] = []
  const suspended = mount(t, 'ConsentGateCard', {
    approval: {
      approval_id: 'appr-susp',
      api_path: 'ForbidLiveStream',
      durable: true,
      decision: 'suspended',
      expires_at: Math.floor(Date.now() / 1000) + 3600,
    },
    onDecide: (d: string) => decided.push(d),
  })
  assert.ok(suspended.text().includes('持久待审批'))
  await suspended.click('允许执行 (Approve)')
  assert.deepEqual(decided, ['approve'])

  const expired = mount(t, 'ConsentGateCard', {
    approval: {
      approval_id: 'appr-exp',
      api_path: 'ForbidLiveStream',
      durable: true,
      decision: 'expired',
    },
    onDecide: () => {},
  })
  assert.ok(expired.text().includes('已过期'))
  assert.equal(expired.elements().filter(node => node.type === 'Button').length, 0)
})

for (const succeeds of [false, true]) {
  test(`L-24 Markdown code-copy ${succeeds ? 'success clears feedback on timeout' : 'rejection stays retryable'}`, async t => {
    const panel = mount(t, 'MarkdownView', { content: '```python\nprint(1)\n```' }, { clipboard: { writeText: async () => { if (!succeeds) throw new Error('denied') } } })
    const label = { textContent: '复制代码' }, classes = new Set()
    const target = { getAttribute: () => encodeURIComponent('print(1)'), querySelector: () => label,
      classList: { add: value => classes.add(value), remove: value => classes.delete(value) } }
    await panel.elements()[0].props.onClick({ target: { closest: () => target }, stopPropagation() {} }); await panel.flush()
    assert.equal(label.textContent, succeeds ? '已复制' : '复制代码')
    if (succeeds) {
      await panel.advance(2000)
      assert.equal(label.textContent, '复制代码')
      assert.equal(classes.size, 0)
    } else assert.ok(panel.text().includes('复制失败'))
  })
}

for (const [name, props, title] of [
  ['AgentSkillsTab', { botId: 'bot-1', scriptSkills: [{ name: 'demo' }], onDeleteScriptSkill() {}, onInspectScriptSkill() {} }, '删除技能'],
  ['AgentGuidelinesTab', { guidelines: [{ id: 'guide-1', instruction: 'demo' }], canEdit: true, onDeleteGuideline() {} }, '删除该准则'],
]) {
  test(`L-24 ${name} exposes delete controls for touch and keyboard users`, t => {
    const panel = mount(t, name, props)
    const button = panel.button(title)
    const owners = panel.elements().filter(node => panel.elements(node).includes(button))
    assert.ok(!owners.some(node => /(?:^|\s)opacity-0(?:\s|$)/.test(node.props.className || '')),
      'Delete actions must remain visible without hover, including large touch screens')
  })
}

test('D-16 AgentPanel mounts the actual input-inbox expression only while its BOT is running', async t => {
  const source = await readFile(new URL('../src/components/panels/AgentPanel.tsx', import.meta.url), 'utf8')
  const line = source.split('\n').find(line => line.includes('<McpInputInbox '))?.trim()
  assert.ok(line?.startsWith('{') && line.endsWith('}'))
  const expression = line.slice(1, -1)
  const entry = 'review-input-gate.tsx'
  const built = await build({
    configFile: false, publicDir: false, logLevel: 'silent',
    plugins: [{ name: 'actual-input-gate', resolveId: id => id.endsWith(entry) ? '\0' + entry : null,
      load: id => id === '\0' + entry ? `export function InputGate({ activeBotId, activeRunsMap }) { const McpInputInbox = 'McpInputInbox'; return (${expression}) }` : null }],
    build: { write: false, minify: false, lib: { entry, formats: ['cjs'] }, rollupOptions: { external: (_id, importer) => Boolean(importer) } },
  })
  const chunks = (Array.isArray(built) ? built : [built]).flatMap(bundle => bundle.output)
  const script = new vm.Script(chunks[0].code)
  const panel = mount(t, 'InputGate', { activeBotId: 'bot-1', activeRunsMap: {} }, { script })
  assert.equal(panel.elements().filter(node => node.type === 'McpInputInbox').length, 0)
  panel.rerender({ activeRunsMap: { 'bot-1': { status: 'running', run_id: 'run-1' } } })
  assert.equal(panel.elements().filter(node => node.type === 'McpInputInbox').length, 1)
  const inboxKey = panel.elements().find(node => node.type === 'McpInputInbox').key
  panel.rerender({ activeRunsMap: { 'bot-1': { status: 'running', run_id: 'real-run-2' } } })
  assert.equal(panel.elements().find(node => node.type === 'McpInputInbox').key, inboxKey,
    'Resolving a temporary run id must not remount the BOT input inbox')
  panel.rerender({ activeRunsMap: { 'bot-1': { status: 'completed', run_id: 'run-1' } } })
  assert.equal(panel.elements().filter(node => node.type === 'McpInputInbox').length, 0)
})

async function exerciseSSEConsumer(script, { events = [], failure = false }) {
  let activeRuns = { 'bot-1': {
    run_id: 'run-1', bot_id: 'bot-1', status: 'running', stream_status: 'thinking',
    start_time: 1, current_step: 1, user_message: 'fixture',
  } }
  let messages = [{ id: 'assistant-1', role: 'assistant', content: '', isStreaming: true,
    streamStatus: 'thinking', codeBlocks: [], startTime: 1 }]
  let refreshes = 0
  let recoveries = 0
  const warnings = []
  const modules = new Map([
    ['@/lib/auth', { getAccessToken: () => 'synthetic-identity' }],
    ['@/lib/agent-questions', questionHelpers],
    ['@/lib/sse', { async *readSSEEvents() {
      yield* events
      if (failure) throw new Error('simulated reader failure')
    } }],
  ])
  const exports = {}
  script.runInNewContext({
    exports, module: { exports },
    console: { ...console, warn: (...args) => warnings.push(args.map(String).join(' ')) },
    require(id) { assert.ok(modules.has(id), `Unexpected runtime import: ${id}`); return modules.get(id) },
  })
  const controller = new AbortController()
  const { consumeSSEStream } = exports.useAgentRun({
    abortControllerRef: { current: controller },
    requestEpochRef: { current: 1 },
    isCurrentBotRequest: (botId, epoch) => botId === 'bot-1' && epoch === 1,
    setIsGenerating: () => {},
    setMessages: update => { messages = typeof update === 'function' ? update(messages) : update },
    setActiveRunsMap: update => { activeRuns = typeof update === 'function' ? update(activeRuns) : update },
    markActiveRunChange: () => {},
    lastTerminalRunRef: { current: {} },
    fetchActiveRuns: async () => { refreshes++ },
    scheduleStreamRecovery: () => { recoveries++ },
    cancelStreamRecovery: () => {},
    fetchBotFiles: async () => {},
    loadBotDetails: async () => {},
    fetchBots: async () => {},
  })
  let error = null
  try {
    await consumeSSEStream({ body: {} }, 'assistant-1', 'bot-1', controller)
  } catch (cause) {
    error = cause instanceof Error ? cause.message : String(cause)
  }
  return { activeRuns, messages, refreshes, recoveries, error, warnings }
}

test('D-16 nonterminal SSE loss preserves the running inbox until authoritative polling', async () => {
  const script = await compileComponent('useAgentRun.ts')
  const cases = [
    {
      name: 'clean EOF',
      mode: { events: [{ event: 'chunk', data: JSON.stringify({ delta: 'partial' }) }] },
    },
    { name: 'reader failure', mode: { failure: true } },
  ]
  for (const { name, mode } of cases) {
    const result = await exerciseSSEConsumer(script, mode)
    assert.equal(result.activeRuns['bot-1']?.status, 'running', name)
    assert.equal(result.refreshes, 1, name)
    assert.equal(result.recoveries, 1, name)
    assert.equal(result.warnings.length, 0, name)
    if (mode.failure) assert.match(result.error, /simulated reader failure/)
    else assert.equal(result.error, null)
  }
  const terminal = await exerciseSSEConsumer(script, { events: [{ event: 'done', data: '{}' }] })
  assert.equal(terminal.activeRuns['bot-1'], undefined)
  assert.equal(terminal.error, null)
  assert.equal(terminal.warnings.length, 0)
  assert.equal(terminal.messages[0].isStreaming, false)
  assert.equal(terminal.recoveries, 0)
})

test('invalid synthetic-case JSON gets an actionable Chinese error without a write', async t => {
  const panel = mount(t, 'SkillReviewPanel', { root: '/skill-packages/asset-1', target: { version_id: 'version-1' }, scripts: ['scripts/run.py'] })
  panel.sent[0].respond({ records: [] }); await panel.flush()
  panel.elements().find(node => node.props['aria-label'] === '合成验证用例 JSON').props.onChange({ target: { value: '{ broken' } })
  panel.render()
  await panel.click('运行测试用例')
  assert.ok(panel.text().includes('测试用例 JSON 格式无效'))
  assert.equal(panel.sent.filter(call => call.method === 'POST').length, 0)
  assert.equal(panel.button('运行测试用例').props.disabled, false)
})

for (const minItems of [undefined, 1]) {
  for (const toggle of [false, true]) {
    test(`C-19 required arrays ${toggle ? 'cleared after selecting' : 'untouched'} obey minItems=${minItems ?? 'absent'}`, async t => {
      const replies = []
      const request = { id: 'input-1', run_id: 'run-1', asset_id: 'asset-1', mode: 'form', state: 'waiting', expires_at: Date.now() / 1000 + 60,
        schema: { type: 'object', required: ['choices'], properties: { choices: { type: 'array', items: { type: 'string', enum: ['one'] }, ...(minItems === undefined ? {} : { minItems }) } } } }
      const panel = mount(t, 'McpInputCard', { request, onRespond: async (_id, _action, content) => { replies.push(structuredClone(content)) } })
      if (toggle) {
        panel.elements().find(node => node.type === 'input').props.onChange({ target: { checked: true } }); panel.render()
        panel.elements().find(node => node.type === 'input').props.onChange({ target: { checked: false } }); panel.render()
      }
      panel.elements().find(node => node.type === 'form').props.onSubmit({ preventDefault() {} }); await panel.flush()
      if (minItems === undefined) assert.deepEqual(replies, [{ choices: [] }])
      else { assert.equal(replies.length, 0); assert.ok(panel.text().includes('至少选择 1 项')) }
    })
  }
}

test('C-19 choosing a historical script hides current source and current-version actions', async t => {
  const panel = mount(t, 'ScriptSkillReview', { botId: 'bot-1', name: 'demo', sourceRevision: 3,
    source: { type: 'source', props: { children: 'print_current_source' } }, actions: { type: 'button', props: { children: 'Run current' } } }, { script: compiled.SkillReviewPanel })
  panel.sent[0].respond({ versions: [{ revision: 3 }, { revision: 2 }] }); await panel.flush()
  assert.ok(panel.text().includes('print_current_source'))
  panel.elements().find(node => node.props['aria-label'] === '脚本历史版本').props.onChange({ target: { value: '2' } }); panel.render()
  assert.ok(!panel.text().includes('print_current_source') && !panel.text().includes('Run current'))
  const review = panel.elements().find(node => typeof node.type === 'function' && node.type.name === 'SkillReviewPanel')
  assert.equal(review.props.target.revision, 2)
})

test('C-19 unknown current revision never labels the source as the selected version', async t => {
  const panel = mount(t, 'ScriptSkillReview', { botId: 'bot-1', name: 'demo',
    source: { type: 'source', props: { children: 'print_current_source' } } }, { script: compiled.SkillReviewPanel })
  panel.sent[0].respond({ versions: [{ revision: 3 }] }); await panel.flush()
  assert.ok(!panel.text().includes('print_current_source'))
  const source = panel.sent.find(call => call.url.endsWith('/versions/3'))
  source.respond({ skill: { revision: 3, code: 'verified_history', input_schema: {} } }); await panel.flush()
  assert.equal(panel.elements().find(node => node.type === 'CodeEditor').props.value, 'verified_history')
})

test('L-23 legacy version reads time out and can retry without reopening the modal', async t => {
  const panel = mount(t, 'ScriptSkillReview', { botId: 'bot-1', name: 'demo' }, { script: compiled.SkillReviewPanel })
  await panel.advance(10000)
  assert.ok(panel.sent[0].options.signal.aborted)
  assert.ok(panel.text().includes('超时'))
  await panel.click('重新读取版本')
  panel.sent[1].respond({ versions: [{ revision: 3 }] }); await panel.flush()
  assert.ok(!panel.text().includes('超时'))
})

test('L-23 legacy version comparisons time out and release the retryable control', async t => {
  const panel = mount(t, 'ScriptSkillReview', { botId: 'bot-1', name: 'demo' }, { script: compiled.SkillReviewPanel })
  panel.sent[0].respond({ versions: [{ revision: 3 }, { revision: 2 }] }); await panel.flush()
  await panel.click('与上一版本比较')
  await panel.advance(10000)
  assert.ok(panel.sent.find(call => call.url.includes('/versions/diff?')).options.signal.aborted)
  assert.ok(panel.text().includes('比较技能版本超时'))
  assert.equal(panel.button('与上一版本比较').props.disabled, false)
})

test('H-11 simultaneous confirmation dialogs use distinct stable accessible labels', t => {
  const props = { title: '确认', description: '测试说明', confirmLabel: '继续', onConfirm() {}, onCancel() {} }
  const first = mount(t, 'ConfirmationDialog', props), second = mount(t, 'ConfirmationDialog', props)
  const getDialog = panel => panel.elements().find(node => node.type === 'dialog')
  const firstId = getDialog(first).props['aria-labelledby'], secondId = getDialog(second).props['aria-labelledby']
  assert.notEqual(firstId, secondId)
  for (const panel of [first, second]) {
    const dialog = getDialog(panel)
    assert.ok(panel.elements().some(node => node.type === 'h2' && node.props.id === dialog.props['aria-labelledby']))
    assert.ok(panel.elements().some(node => node.type === 'p' && node.props.id === dialog.props['aria-describedby']))
  }
  first.rerender({ busy: true })
  assert.equal(getDialog(first).props['aria-labelledby'], firstId)
})

test('analyzePythonScript labels list_skill_packages and use_skill_package calls clearly', async () => {
  const cardScript = await compileComponent('AgentMessageCards')
  const exports: any = {}
  const reactStub = { useState: (v: any) => [v, () => {}], useMemo: (f: any) => f(), useEffect() {} }
  cardScript.runInNewContext({
    exports, module: { exports },
    require(id: string) {
      if (id === 'react') return reactStub
      if (id === 'react/jsx-runtime') return { jsx: () => null, jsxs: () => null, Fragment: 'Fragment' }
      if (id === 'lucide-react') return new Proxy({}, { get: (_, k) => String(k) })
      return {}
    },
  })
  const listed = exports.analyzePythonScript("exts = list_skill_packages()\nprint(exts)")
  assert.equal(listed.stepTitle, '查看已关联技能包')
  assert.ok(listed.toolsUsed.includes('list_skill_packages'))
  const called = exports.analyzePythonScript("use_skill_package(action='call-tool', extension_id='e1', resource='search_issues')")
  assert.equal(called.stepTitle, '调用 MCP 工具 search_issues')
  assert.ok(called.toolsUsed.includes('use_skill_package'))
})
