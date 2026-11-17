import assert from 'node:assert/strict'
import { test } from 'node:test'
import { compileComponent, mountComponent } from './test-mcp-observation.mjs'

const compiled = Object.fromEntries(await Promise.all(['McpAgentToolsPanel', 'McpRuntimeVersionsPanel', 'McpConfigImportPanel'].map(async name => [name, await compileComponent(name)])))
const digest = 'a'.repeat(64)
const field = (panel, label) => panel.elements().find(element => element.props['aria-label'] === label)
const change = (panel, label, value) => { field(panel, label).props.onChange({ target: { value } }); panel.render() }
const pkg = { registry_type: 'npm', identifier: 'example', version: '1.0.0', entrypoint: '', arguments: ['--zone', 'UTC'], secret_env_names: [] }
function propsFor(request) {
  const errors = [], drafts = [], changed = []
  return { request, errors, drafts, changed, run: async (_label, action) => { try { await action() } catch (error) { errors.push(error.message) } }, onDraftChange: value => drafts.push(value), onChanged: async () => { changed.push(true) } }
}

test('an agent subset is saved separately from connection policy and supports empty selection', async t => {
  const calls = []
  let saved = { generation: 0, asset_version: 2, mode: 'connection', tools: {}, effective: ['read'], available: { read: digest } }
  const props = propsFor(async (url, options = {}) => {
    calls.push({ url, options })
    if (options.method === 'PUT') { const value = JSON.parse(options.body); saved = { ...saved, ...value, generation: 1, effective: [] }; return saved }
    return saved
  })
  const panel = mountComponent(t, compiled.McpAgentToolsPanel, 'McpAgentToolsPanel', { ...props, botId: 'agent-a', assetId: 'connection', version: 2, disabled: false,
    tools: [{ name: 'read', schema_digest: digest, policy: { enabled: true, schema_digest: digest } }, { name: 'denied', schema_digest: digest, policy: null }] })
  await panel.flush()
  field(panel, '只使用为当前智能体选择的工具').props.onChange(); panel.render()
  assert.equal(field(panel, '当前智能体使用 denied'), undefined)
  field(panel, '当前智能体使用 read').props.onChange({ target: { checked: false } }); panel.render()
  await panel.click('保存当前智能体工具范围')
  const call = calls.at(-1)
  assert.equal(call.url, '/bots/agent-a/mcp/connection/tools')
  assert.deepEqual(JSON.parse(call.options.body), { expected_generation: 0, expected_version: 2, mode: 'selected', tools: {} })
  assert.equal(props.drafts.at(-1), false)
})

test('runtime preparation preserves args and never activates the built candidate', async t => {
  const calls = []
  const props = propsFor(async (url, options = {}) => {
    calls.push({ url, options })
    if (url === '/mcp/installations') return { items: [] }
    if (options.method === 'POST') return { installation: { id: 'candidate', name: 'Example', state: 'queued', kind: 'candidate' } }
    return { asset_version: 2, package: pkg, versions: [], resolved_version: '1.0.0' }
  })
  const panel = mountComponent(t, compiled.McpRuntimeVersionsPanel, 'McpRuntimeVersionsPanel', { ...props, assetId: 'connection', version: 2, name: 'Example', disabled: false, currentTools: [] })
  await panel.flush()
  assert.equal(field(panel, '运行版本启动参数').props.value, '["--zone","UTC"]')
  change(panel, '运行版本包版本', '2.0.0')
  await panel.click('准备候选版本')
  const body = JSON.parse(calls.at(-1).options.body)
  assert.equal(body.package.version, '2.0.0')
  assert.deepEqual(body.package.arguments, ['--zone', 'UTC'])
  assert.ok(!calls.some(call => call.url.endsWith('/activate')))
  assert.equal(props.changed.length, 0)
})

test('candidate validation and activation require separate explicit actions', async t => {
  const calls = []
  let state = { asset_version: 2, package: pkg, resolved_version: '1.0.0', versions: [{ id: 'candidate', package: { ...pkg, version: '2.0.0' }, resolved_version: '2.0.0', current: false, state: 'ready', validated: false, tools: [] }] }
  const props = propsFor(async (url, options = {}) => {
    calls.push({ url, options })
    if (url === '/mcp/installations') return { items: [] }
    if (url.endsWith('/validate')) { state = { ...state, versions: state.versions.map(version => ({ ...version, validated: true, tools: [{ name: 'new', schema_digest: digest }] })) }; return state }
    if (url.endsWith('/activate')) return { id: 'connection', version: 3 }
    return state
  })
  const panel = mountComponent(t, compiled.McpRuntimeVersionsPanel, 'McpRuntimeVersionsPanel', { ...props, assetId: 'connection', version: 2, name: 'Example', disabled: false, currentTools: [] })
  await panel.flush()
  assert.equal(panel.button('使用此版本').props.disabled, true)
  await panel.click('验证连接与工具')
  assert.ok(panel.text().replace(/\s+/g, ' ').includes('新增 1 项'))
  await panel.click('使用此版本')
  assert.ok(!calls.some(call => call.url.endsWith('/activate')))
  await panel.click('确认切换运行版本')
  assert.equal(calls.at(-1).url, '/mcp/connection/runtime-versions/candidate/activate')
  assert.deepEqual(JSON.parse(calls.at(-1).options.body), { expected_version: 2 })
  assert.equal(props.changed.length, 1)
})

test('invalid runtime JSON stays editable and never starts a build', async t => {
  const calls = []
  const props = propsFor(async url => { calls.push(url); return url === '/mcp/installations' ? { items: [] } : { package: pkg, versions: [] } })
  const panel = mountComponent(t, compiled.McpRuntimeVersionsPanel, 'McpRuntimeVersionsPanel', { ...props, assetId: 'connection', version: 2, name: 'Example', disabled: false, currentTools: [] })
  await panel.flush()
  change(panel, '运行版本启动参数', '[bad')
  await panel.click('准备候选版本')
  assert.ok(props.errors[0].includes('有效的 JSON'))
  assert.equal(calls.length, 2)
  assert.equal(field(panel, '运行版本启动参数').props.value, '[bad')
})

test('mixed import preview preserves unsupported entries and submits one chosen definition', async t => {
  const document = { mcpServers: { Remote: { url: 'https://example.org/mcp' }, Shell: { command: 'sh', args: ['-c', 'bad'] } } }
  const calls = []
  const props = propsFor(async (url, options) => {
    calls.push({ url, options })
    return url.endsWith('/preview') ? { entries: [{ name: 'Remote', supported: true, kind: 'remote', config: document.mcpServers.Remote }, { name: 'Shell', supported: false, reason: '不支持 sh' }] } : { asset_id: 'new-connection' }
  })
  const panel = mountComponent(t, compiled.McpConfigImportPanel, 'McpConfigImportPanel', { ...props, initialText: JSON.stringify(document), onAdded: async () => {}, onManage: () => {} })
  await panel.click('预览配置')
  assert.ok(panel.text().includes('不支持 sh'))
  await panel.click('导入 Remote')
  assert.deepEqual(JSON.parse(calls.at(-1).options.body), { name: 'Remote', definition: document.mcpServers.Remote })
  assert.equal(field(panel, '待导入 MCP 配置 JSON').props.value, JSON.stringify(document))
  assert.ok(panel.button('管理 Remote'))
})

test('a failed entry import keeps the preview and its original JSON for retry', async t => {
  const original = JSON.stringify({ mcpServers: { Example: { command: 'npx', args: ['example@1.0.0'] } } })
  const props = propsFor(async url => {
    if (url.endsWith('/preview')) return { entries: [{ name: 'Example', supported: true, kind: 'package', package: pkg }] }
    throw new Error('queue unavailable')
  })
  const panel = mountComponent(t, compiled.McpConfigImportPanel, 'McpConfigImportPanel', { ...props, initialText: original, onAdded: async () => {}, onManage: () => {} })
  await panel.click('预览配置'); await panel.click('导入 Example')
  assert.deepEqual(props.errors, ['queue unavailable'])
  assert.equal(field(panel, '待导入 MCP 配置 JSON').props.value, original)
  assert.ok(panel.button('导入 Example'))
  assert.equal(props.drafts.at(-1), true)
})
