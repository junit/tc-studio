import assert from 'node:assert/strict'
import { test } from 'node:test'
import { compileComponent, mountComponent } from './test-mcp-observation.mjs'

const compiled = await compileComponent('ExtensionManagerDialog')
const tool = (name, policy = null) => ({ name, description: `Use ${name}`, inputSchema: { type: 'object' }, schema_digest: 'a'.repeat(64), policy })
const directory = (tools = [], stale = false) => ({ stale, catalog: { tools, resources: [], prompts: [] } })
const toolList = panel => panel.elements().find(element => element.type === 'McpToolList').props
function selectTool(panel, name, enabled) { toolList(panel).onPolicyChange(name, { enabled }); panel.render() }

async function mount(t, { config = {}, snapshot = { stale: true, catalog: null }, access = { allowed: true, reason: '' }, credentials = {}, bindings = [], admin = true, others = [], onClose = () => {} } = {}) {
  const asset = { id: 'connection', kind: 'mcp', name: 'Reports', version: 2, enabled: true, owned: true, visibility: 'personal', credentials,
    config: { url: 'https://example.org/mcp', transport: 'streamable-http', auth_type: 'none', ...config } }
  const panel = mountComponent(t, compiled, 'ExtensionManagerDialog', { initialTab: 'mcp', botId: 'public-bot', initialConnection: asset.id, onClose }, [
    ['react-dom', { createPortal: value => value }], ['lucide-react', { X: 'X', Loader2: 'Loader2', ChevronDown: 'ChevronDown' }],
    ['./McpObservationPanel', { McpObservationPanel: 'McpObservationPanel' }], ['./McpCapacityPanel', { McpCapacityPanel: 'McpCapacityPanel' }],
    ['./ExtensionMarketPanel', { ExtensionMarketPanel: 'ExtensionMarketPanel' }],
  ])
  for (let round = 0; round < 4; round++) {
    for (const request of panel.sent.filter(call => !call.settled)) {
      if (request.url.endsWith('/api/extensions')) request.respond({ assets: [asset, ...others], secrets_available: true, can_manage_templates: admin, mcp_access: access })
      else if (request.url.endsWith('/bindings')) request.respond({ personal: bindings, templates: [] })
      else if (request.url.endsWith('/catalog')) request.respond(snapshot)
      else if (request.url.includes('/jobs?')) request.respond({ jobs: [], next_cursor: null })
      else if (request.url.endsWith('/storage')) request.respond({ personal: {}, limits: {} })
      else if (request.url.endsWith('/oauth/status')) request.respond({ asset_version: 2, authorized: false, remote_revocation: null })
      else assert.fail(`Unexpected initial request ${request.url}`)
    }
    await panel.flush()
  }
  return panel
}

test('ordinary setup does not contain protocol subscriptions or raw capacity diagnostics', async t => {
  const panel = await mount(t, { admin: false })
  assert.ok(!panel.text().includes('诊断与可选功能'))
  assert.ok(!panel.elements().some(element => element.props.id === 'extension-utility-mcp_diagnostics'))
  await panel.click('连接设置')
  assert.ok(!panel.elements().some(element => ['McpObservationPanel', 'McpCapacityPanel'].includes(element.type)))
})

test('a template connection gives administrators a direct path to its image settings while preserving drafts', async t => {
  const template = { id: 'time-runtime', kind: 'stdio_template', name: 'Time runtime', version: 3, enabled: true, owned: false,
    visibility: 'shared', credentials: {}, config: { image: 'sha256:' + 'a'.repeat(64), command: ['/app/time'], network: 'none', secret_env_names: [] } }
  const panel = await mount(t, { config: { url: '', transport: 'stdio', stdio_template_id: template.id, stdio_template_version: 3 }, others: [template] })
  await panel.click('连接设置')
  const field = label => panel.elements().find(element => element.props['aria-label'] === label)
  const name = panel.elements().find(element => element.type === 'input' && element.props.value === 'Reports')
  name.props.onChange({ target: { value: 'Unsaved time' } }); panel.render()
  await panel.click('管理此运行环境')
  const confirmation = () => panel.elements().find(element => element.type === 'ConfirmationDialog')
  assert.equal(confirmation().props.title, '放弃未保存的更改？')
  confirmation().props.onCancel(); panel.render()
  assert.ok(panel.elements().some(element => element.type === 'input' && element.props.value === 'Unsaved time'))
  await panel.click('管理此运行环境')
  confirmation().props.onConfirm(); panel.render(); await panel.flush()
  assert.equal(field('启动模板镜像').props.value, template.config.image)
  assert.equal(field('启动模板命令').props.value, '/app/time')
  assert.ok(!panel.sent.some(call => call.method !== 'GET'), 'Navigation must not save a template or replace a connection')
})

test('a regular user sees the runtime owner without being offered image editing', async t => {
  const panel = await mount(t, { admin: false, config: { url: '', transport: 'stdio', stdio_template_id: 'time-runtime', stdio_template_version: 3 } })
  await panel.click('连接设置')
  assert.ok(panel.text().includes('如需修改，请联系管理员'))
  assert.ok(!panel.elements().some(element => element.type === 'button' && panel.text(element) === '管理此运行环境'))
})

test('ordinary MCP setup needs one read and one explicit tool selection, without watchers or templates', async t => {
  const panel = await mount(t)
  assert.ok(panel.text().includes('已添加，尚未连接'))
  assert.equal(panel.elements().find(element => element.props.id === 'mcp-content-connection').props.hidden, true)
  assert.ok(!panel.elements().some(element => ['McpObservationPanel', 'McpCapacityPanel'].includes(element.type)))
  assert.equal(panel.sent.filter(call => call.method !== 'GET').length, 0, 'Opening a saved connection never starts remote activity')
  await panel.click('连接并读取工具')
  const read = panel.sent.at(-1)
  assert.ok(read.url.endsWith('/catalog/refresh'))
  read.respond(directory([tool('lookup'), tool('write')]))
  await panel.flush()
  assert.equal(toolList(panel).tools.every(tool => !tool.policy?.enabled), true)
  assert.equal(panel.button('选择工具并关联智能体').props.disabled, false)
  selectTool(panel, 'lookup', true)
  await panel.click('保存并关联当前智能体')
  const save = panel.sent.at(-1)
  const payload = JSON.parse(save.options.body)
  assert.ok(save.url.endsWith('/setup'))
  assert.equal(payload.bot_id, 'public-bot')
  assert.equal(payload.expected_version, 2)
  assert.equal(payload.tools.lookup.enabled, true)
  assert.equal(payload.tools.lookup.require_approval, true)
  assert.equal(payload.tools.write.enabled, false)
  save.respond({ bindings: ['connection'], catalog: directory([tool('lookup', { ...payload.tools.lookup }), tool('write', { ...payload.tools.write })]) })
  await panel.flush()
  assert.ok(panel.text().includes('已为当前智能体配置'))
  assert.ok(panel.button('停止使用'))
  assert.ok(!panel.sent.some(call => call.url.endsWith('/test') || call.url.includes('/observation')))
  await panel.click('停止使用')
  assert.equal(panel.sent.at(-1).url, '/api/extensions/bots/public-bot/bindings/connection')
  assert.equal(panel.sent.at(-1).method, 'DELETE')
  panel.sent.at(-1).respond({ saved: true, personal: [], templates: [] }); await panel.flush()
  assert.ok(panel.text().includes('尚未用于当前智能体'))
})

test('missing credentials give a direct next action and preserve the existing connection', async t => {
  const panel = await mount(t, { config: { auth_type: 'headers', secret_header_names: ['API_KEY'] } })
  assert.ok(panel.text().includes('需要填写服务凭据'))
  await panel.click('填写凭据')
  assert.equal(panel.elements().find(element => element.props.id === 'mcp-content-connection').props.hidden, false)
  assert.equal(panel.elements().find(element => element.props['aria-label'] === 'header.API_KEY').props.type, 'password')
  assert.ok(!panel.sent.some(call => call.method !== 'GET'))
})

test('a failed read preserves valid persisted definitions and releases controls for retry', async t => {
  const panel = await mount(t, { snapshot: directory([tool('lookup')]) })
  await panel.click('重新读取工具')
  panel.sent.at(-1).respond({ detail: 'Service unavailable' }, 503); await panel.flush()
  panel.sent.at(-1).respond(directory([tool('lookup')])); await panel.flush()
  assert.ok(panel.text().includes('Service unavailable'))
  assert.ok(!panel.text().includes('需要重新读取工具'))
  assert.equal(toolList(panel).disabled, false)
  assert.ok(!panel.button('重新读取工具').props.disabled)
  // No implicit grant is created by keeping a previously read directory.
  assert.equal(panel.button('选择工具并关联智能体').props.disabled, false)
})

test('a failed refresh still honors a server-side catalog invalidation', async t => {
  const panel = await mount(t, { snapshot: directory([tool('lookup')]) })
  await panel.click('重新读取工具')
  panel.sent.at(-1).respond({ detail: 'Connection changed' }, 409); await panel.flush()
  panel.sent.at(-1).respond(directory([tool('lookup')], true)); await panel.flush()
  assert.ok(panel.text().includes('需要重新读取工具'))
  assert.ok(toolList(panel).disabled)
  assert.equal(panel.button('选择工具并关联智能体').props.disabled, false)
})

test('browser authorization has one return action and never enables tools on its own', async t => {
  const panel = await mount(t, { config: { auth_type: 'oauth' } })
  await panel.click('授权并读取工具')
  assert.ok(panel.sent.at(-1).url.endsWith('/oauth/authorize'))
  panel.sent.at(-1).respond({ authorization_url: 'https://auth.example.org/authorize?state=synthetic' }); await panel.flush()
  assert.ok(panel.text().includes('打开授权页面'))
  await panel.click('已完成授权，读取工具')
  assert.ok(panel.sent.at(-1).url.endsWith('/catalog/refresh'))
  panel.sent.at(-1).respond(directory([tool('lookup')])); await panel.flush()
  panel.sent.at(-1).respond({ asset_version: 2, authorized: true, remote_revocation: null }); await panel.flush()
  assert.ok(!panel.text().includes('打开授权页面'))
  assert.equal(!!toolList(panel).tools[0].policy?.enabled, false)
})

test('a changed definition requires a new explicit selection rather than reusing an old grant', async t => {
  const panel = await mount(t, { snapshot: directory([tool('lookup', { enabled: true, schema_digest: 'b'.repeat(64), risk: 'read', require_approval: false })]) })
  assert.ok(toolList(panel).tools[0].needs_review)
  assert.equal(!!toolList(panel).tools[0].policy?.enabled, false)
  assert.equal(panel.button('选择工具并关联智能体').props.disabled, false)
})

test('disabled extension capability is explained and cannot be reported as ready', async t => {
  const panel = await mount(t, { access: { allowed: false, reason: '管理员已关闭扩展能力' }, snapshot: directory([tool('lookup', { enabled: true, schema_digest: 'a'.repeat(64), risk: 'write', require_approval: true })]) })
  assert.ok(panel.text().includes('管理员已关闭扩展能力'))
  assert.equal(panel.button('选择工具并关联智能体').props.disabled, false)
})

test('a user can turn off the last enabled tool without deleting the saved connection', async t => {
  const panel = await mount(t, { bindings: ['connection'], snapshot: directory([tool('lookup', { enabled: true, schema_digest: 'a'.repeat(64), risk: 'write', require_approval: true })]) })
  selectTool(panel, 'lookup', false)
  await panel.click('保存工具选择')
  const save = panel.sent.at(-1), payload = JSON.parse(save.options.body)
  assert.equal(payload.tools.lookup.enabled, false)
  save.respond({ bindings: ['connection'], catalog: directory([tool('lookup', payload.tools.lookup)]) }); await panel.flush()
  assert.ok(panel.text().includes('所有工具已关闭'))
  assert.ok(!panel.sent.some(call => call.method === 'DELETE'))
})

test('administrator diagnostics are separate from setup and notification tests mount only on demand', async t => {
  const panel = await mount(t, { bindings: ['connection'] })
  assert.ok(!panel.text().includes('变更通知测试'))
  await panel.click('MCP 诊断')
  assert.ok(panel.text().includes('选择要排查的个人连接'))
  assert.ok(!panel.elements().some(element => element.type === 'McpCapacityPanel'))
  const connection = panel.elements().find(element => element.type === 'button' && panel.text(element).startsWith('Reports '))
  assert.ok(connection)
  connection.props.onClick(); panel.render()
  panel.sent.at(-1).respond(directory()); await panel.flush()
  assert.ok(panel.elements().some(element => element.type === 'McpCapacityPanel'))
  assert.ok(!panel.elements().some(element => element.props['aria-label'] === '当前智能体关联'))
  assert.ok(!panel.text().includes('停止使用'))
  assert.ok(!panel.elements().some(element => element.type === 'McpObservationPanel'))
  const details = panel.elements().find(element => element.type === 'details' && typeof element.props.onToggle === 'function')
  details.props.onToggle({ currentTarget: { open: true } }); panel.render()
  assert.ok(panel.elements().some(element => element.type === 'McpObservationPanel'))
  assert.ok(panel.text().includes('不是工具调用的前置步骤'))
  details.props.onToggle({ currentTarget: { open: false } }); panel.render()
  assert.ok(!panel.elements().some(element => element.type === 'McpObservationPanel'))
  await panel.click('返回我的连接')
  assert.ok(!panel.elements().some(element => ['McpObservationPanel', 'McpCapacityPanel'].includes(element.type)))
  assert.ok(!panel.sent.some(call => call.method !== 'GET'))
})

test('credential failure keeps the saved connection baseline and retries only unfinished credentials', async t => {
  const panel = await mount(t, { config: { auth_type: 'bearer' } })
  await panel.click('连接设置')
  panel.elements().find(element => element.props.placeholder === 'https://service.example/mcp').props.onChange({ target: { value: 'https://example.org/updated' } }); panel.render()
  panel.elements().find(element => element.props['aria-label'] === 'token').props.onChange({ target: { value: 'synthetic' } }); panel.render()
  await panel.click('保存并连接')
  const savedDefinition = panel.sent.find(call => call.method === 'PUT' && call.url.endsWith('/mcp/connection'))
  const saved = { ...JSON.parse(savedDefinition.options.body), id: 'connection', kind: 'mcp', version: 3, owned: true, credentials: {} }
  savedDefinition.respond(saved); await panel.flush()
  panel.sent.find(call => !call.settled && call.url.endsWith('/credentials')).respond({ detail: 'Temporary credential failure' }, 503)
  for (const read of panel.sent.filter(call => !call.settled && call.url.endsWith('/catalog'))) read.respond({ stale: true, catalog: null })
  await panel.flush()
  assert.ok(panel.text().includes('连接配置已保存；凭据保存失败'))
  assert.equal(panel.elements().find(element => element.props['aria-label'] === 'token').props.value, 'synthetic')
  await panel.click('连接设置')
  await panel.click('保存并连接')
  assert.equal(panel.sent.filter(call => call.method === 'PUT' && call.url.endsWith('/mcp/connection')).length, 1)
  const retry = panel.sent.filter(call => call.url.endsWith('/credentials')).at(-1)
  assert.equal(JSON.parse(retry.options.body).expected_version, 3)
  assert.equal(JSON.parse(retry.options.body).values.token, 'synthetic')
})

test('credential failure catalog reconciliation blocks tool edits until the saved snapshot is loaded', async t => {
  const snapshot = directory([tool('lookup', { enabled: true, schema_digest: 'a'.repeat(64), risk: 'read', require_approval: false })])
  const panel = await mount(t, { config: { auth_type: 'bearer' }, credentials: { token: { configured: true } }, snapshot, bindings: ['connection'] })
  await panel.click('连接设置')
  panel.elements().find(element => element.props['aria-label'] === 'token').props.onChange({ target: { value: 'fixture-pending-token' } }); panel.render()
  await panel.click('保存并连接')
  panel.sent.at(-1).respond({ detail: 'Temporary credential failure' }, 503); await panel.flush()
  const reread = panel.sent.find(call => !call.settled && call.url.endsWith('/catalog'))
  assert.ok(reread)
  assert.equal(toolList(panel).disabled, true)
  selectTool(panel, 'lookup', false)
  assert.equal(toolList(panel).tools[0].policy.enabled, true)
  reread.respond(snapshot); await panel.flush()
  assert.equal(toolList(panel).disabled, false)
  selectTool(panel, 'lookup', false)
  assert.equal(toolList(panel).tools[0].policy.enabled, false)
  assert.ok(panel.button('保存工具选择'))
  assert.equal(panel.sent.filter(call => call.url.endsWith('/setup')).length, 0)
})

test('linked policy changes have one save action and never reapply the bot association', async t => {
  const panel = await mount(t, { bindings: ['connection'], access: { allowed: false, reason: '扩展能力已关闭' }, snapshot: directory([tool('lookup', { enabled: true, schema_digest: 'a'.repeat(64), risk: 'read', require_approval: false })]) })
  selectTool(panel, 'lookup', false)
  await panel.click('连接设置')
  panel.elements().find(element => element.props.placeholder === 'https://service.example/mcp').props.onChange({ target: { value: 'https://example.org/draft' } }); panel.render()
  assert.equal(panel.elements().filter(element => element.type === 'button' && panel.text(element) === '保存工具选择').length, 1)
  assert.equal(panel.button('保存工具选择').props.disabled, false)
  await panel.click('保存工具选择')
  const save = panel.sent.at(-1)
  assert.equal('bot_id' in JSON.parse(save.options.body), false)
  save.respond({ bindings: null, catalog: directory([tool('lookup', { enabled: false, schema_digest: 'a'.repeat(64), risk: 'read', require_approval: false })]) }); await panel.flush()
  assert.equal(panel.elements().find(element => element.props.placeholder === 'https://service.example/mcp').props.value, 'https://example.org/draft')
  assert.ok(panel.text().includes('已关联当前智能体'))
})

test('interrupting a save fences a late success and prevents the remaining write steps', async t => {
  const panel = await mount(t, { config: { auth_type: 'bearer' } })
  await panel.click('连接设置')
  panel.elements().find(element => element.props.placeholder === 'https://service.example/mcp').props.onChange({ target: { value: 'https://example.org/updated' } }); panel.render()
  panel.elements().find(element => element.props['aria-label'] === 'token').props.onChange({ target: { value: 'synthetic' } }); panel.render()
  await panel.click('保存并连接')
  const pending = panel.sent.at(-1)
  await panel.click('中断等待')
  assert.ok(pending.options.signal.aborted)
  pending.respond({ ...JSON.parse(pending.options.body), id: 'connection', kind: 'mcp', version: 3, owned: true, credentials: {} }); await panel.flush()
  assert.equal(panel.sent.filter(call => call.url.endsWith('/credentials')).length, 0)
  assert.ok(panel.text().includes('请求已中断'))
})

test('a slow connection leaves navigation and close available, and switching fences a late catalog', async t => {
  const other = { id: 'other', kind: 'mcp', name: 'Other connection', version: 1, owned: true, visibility: 'personal', enabled: true,
    credentials: {}, config: { url: 'https://other.example/mcp', auth_type: 'none' } }
  const panel = await mount(t, { others: [other] })
  await panel.click('连接并读取工具')
  const pending = panel.sent.at(-1)
  assert.equal(!!panel.button('关闭').props.disabled, false)
  assert.equal(!!panel.button('技能包').props.disabled, false)
  const switcher = panel.elements().find(element => element.type === 'button' && panel.text(element).startsWith('Other connection '))
  assert.ok(switcher && !switcher.props.disabled)
  switcher.props.onClick(); panel.render(); await panel.flush()
  assert.ok(pending.options.signal.aborted)
  const currentRead = panel.sent.find(call => !call.settled && call.url.endsWith('/mcp/other/catalog'))
  currentRead.respond(directory([tool('other-tool')])); await panel.flush()
  pending.respond(directory([tool('late-old-tool')])); await panel.flush()
  assert.equal(toolList(panel).tools[0].name, 'other-tool')
  assert.ok(!panel.text().includes('已连接。'))
  await panel.click('重新读取工具')
  assert.ok(panel.sent.at(-1).url.endsWith('/mcp/other/catalog/refresh'))
})

test('closing during a slow connection aborts waiting immediately', async t => {
  let closed = false
  const panel = await mount(t, { onClose: () => { closed = true } })
  await panel.click('连接并读取工具')
  const pending = panel.sent.at(-1)
  await panel.click('关闭')
  assert.ok(closed && pending.options.signal.aborted)
  panel.unmount()
  pending.respond(directory([tool('late')])); await panel.flush()
})

test('circuit rejection explains the retry delay without invalidating a valid directory or its grants', async t => {
  const panel = await mount(t, { snapshot: directory([tool('lookup', { enabled: true, schema_digest: 'a'.repeat(64), risk: 'read', require_approval: false })]) })
  await panel.click('重新读取工具')
  panel.sent.at(-1).respond({ detail: { code: 'circuit_open', message: 'MCP 服务连续失败，已暂时停止新请求', retry_after: 30 } }, 503)
  await panel.flush()
  panel.sent.at(-1).respond(directory([tool('lookup', { enabled: true, schema_digest: 'a'.repeat(64), risk: 'read', require_approval: false })])); await panel.flush()
  assert.ok(panel.text().includes('30') && panel.text().includes('秒'))
  assert.equal(toolList(panel).disabled, false)
  assert.equal(toolList(panel).tools[0].policy.enabled, true)
  assert.equal(!!panel.button('保存并关联当前智能体').props.disabled, false)
})

test('an approved missing stdio image is recovered in the background and reread automatically', async t => {
  const panel = await mount(t, { snapshot: directory([tool('lookup')]) })
  await panel.click('重新读取工具')
  panel.sent.at(-1).respond({ detail: { code: 'stdio_image_recovery_queued', message: '本机服务镜像不存在', recovery_id: 'recovery-1' } }, 503)
  await panel.flush()
  assert.ok(panel.text().includes('正在按已审核的软件来源自动恢复'))
  assert.ok(panel.button('正在恢复运行环境…').props.disabled)

  panel.advance(500)
  const recovery = panel.sent.at(-1)
  assert.ok(recovery.url.endsWith('/mcp/installations/recovery-1'))
  recovery.respond({ state: 'repaired' })
  await panel.flush()

  const refreshedAsset = { id: 'connection', kind: 'mcp', name: 'Reports', version: 3, enabled: true, owned: true, visibility: 'personal', credentials: {},
    config: { url: 'https://example.org/mcp', transport: 'streamable-http', auth_type: 'none' } }
  for (let round = 0; round < 4; round++) {
    for (const request of panel.sent.filter(call => !call.settled)) {
      if (request.url === '/api/extensions') request.respond({ assets: [refreshedAsset], secrets_available: true, can_manage_templates: true, mcp_access: { allowed: true, reason: '' } })
      else if (request.url.endsWith('/bindings')) request.respond({ personal: [], templates: [] })
      else if (request.url.endsWith('/catalog/refresh')) continue
      else if (request.url.endsWith('/catalog')) request.respond(directory([tool('lookup')]))
      else if (request.url.includes('/jobs?')) request.respond({ jobs: [], next_cursor: null })
      else if (request.url.endsWith('/storage')) request.respond({ personal: {}, limits: {} })
      else assert.fail(`Unexpected recovery request ${request.url}`)
    }
    await panel.flush()
  }
  const reread = panel.sent.find(call => !call.settled && call.url.endsWith('/catalog/refresh'))
  assert.ok(reread, panel.sent.filter(call => !call.settled).map(call => call.url).join(', '))
  reread.respond(directory([tool('lookup')]))
  await panel.flush()
  assert.ok(panel.text().includes('已连接。选择需要的工具'))
})

test('leaving while a repaired runtime reloads cannot reselect the old connection or read its tools', async t => {
  const other = { id: 'other', kind: 'mcp', name: 'Other', version: 1, enabled: true, owned: true, visibility: 'personal', credentials: {}, config: { url: 'https://other.example/mcp', auth_type: 'none' } }
  const panel = await mount(t, { others: [other], snapshot: directory([tool('lookup')]) })
  await panel.click('重新读取工具')
  panel.sent.at(-1).respond({ detail: { code: 'stdio_image_recovery_queued', recovery_id: 'recovery-1' } }, 503)
  await panel.flush()
  panel.advance(500)
  panel.sent.at(-1).respond({ state: 'repaired' }); await panel.flush()
  const reloading = panel.sent.at(-1)
  assert.equal(reloading.url, '/api/extensions')
  const switcher = panel.elements().find(element => element.type === 'button' && panel.text(element).startsWith('Other '))
  switcher.props.onClick(); panel.render(); await panel.flush()
  assert.ok(reloading.options.signal.aborted)
  reloading.respond({ assets: [other], secrets_available: true, can_manage_templates: true })
  await panel.flush()
  assert.ok(panel.text().includes('Other'))
  assert.equal(panel.sent.filter(call => call.url.endsWith('/catalog/refresh')).length, 1)
  assert.equal(panel.elements().find(element => element.type === 'h3').props.children, 'Other')
})

test('connection settings expose the current bot association and a direct route to tool selection', async t => {
  const panel = await mount(t)
  await panel.click('连接设置')
  assert.ok(panel.text().includes('尚未关联当前智能体'))
  await panel.click('选择工具并关联智能体')
  assert.equal(panel.elements().find(element => element.props.id === 'mcp-content-tools').props.hidden, false)
  assert.ok(panel.button('选择工具并关联智能体'))
})

test('linked connection settings keep association above deletion and return to tools without writing', async t => {
  const panel = await mount(t, { bindings: ['connection'], snapshot: directory([tool('lookup', { enabled: true, schema_digest: 'a'.repeat(64), risk: 'read', require_approval: false })]) })
  await panel.click('连接设置')
  const elements = panel.elements()
  const association = elements.findIndex(element => element.props['aria-label'] === '当前智能体关联')
  const deletion = elements.findIndex(element => element.props['aria-label'] === '删除个人扩展')
  assert.ok(association >= 0 && deletion > association)
  assert.ok(panel.text().includes('已关联当前智能体'))
  await panel.click('查看已关联工具')
  assert.equal(panel.elements().find(element => element.props.id === 'mcp-content-tools').props.hidden, false)
  assert.equal(toolList(panel).tools[0].policy.enabled, true)
  assert.equal(panel.sent.filter(call => call.method !== 'GET').length, 0)
})

test('interrupt releases controls before the old fetch settles and a new read owns the result', async t => {
  const panel = await mount(t)
  await panel.click('连接并读取工具')
  const previous = panel.sent.at(-1)
  await panel.click('中断等待')
  assert.ok(previous.options.signal.aborted && !panel.text().includes('连接并读取工具…'))
  await panel.click('连接并读取工具')
  const next = panel.sent.at(-1)
  previous.respond({ detail: 'Late failure' }, 503); await panel.flush()
  assert.equal(panel.sent.at(-1), next, 'The interrupted read must not start another catalog fetch')
  next.respond(directory([tool('new-result')])); await panel.flush()
  assert.equal(toolList(panel).tools[0].name, 'new-result')
  assert.ok(!panel.text().includes('Late failure'))
})

test('leaving an in-flight save keeps draft confirmation and fences the remaining credential write', async t => {
  const panel = await mount(t, { config: { auth_type: 'bearer' } })
  await panel.click('连接设置')
  panel.elements().find(element => element.props.placeholder === 'https://service.example/mcp').props.onChange({ target: { value: 'https://example.org/updated' } }); panel.render()
  panel.elements().find(element => element.props['aria-label'] === 'token').props.onChange({ target: { value: 'synthetic' } }); panel.render()
  await panel.click('保存并连接')
  const pending = panel.sent.at(-1)
  await panel.click('技能包')
  const confirmation = panel.elements().find(element => element.type === 'ConfirmationDialog')
  assert.ok(confirmation && !pending.options.signal.aborted)
  confirmation.props.onConfirm(); panel.render(); await panel.flush()
  assert.ok(pending.options.signal.aborted)
  pending.respond({ ...JSON.parse(pending.options.body), id: 'connection', kind: 'mcp', version: 3, owned: true, credentials: {} }); await panel.flush()
  assert.equal(panel.sent.filter(call => call.url.endsWith('/credentials')).length, 0)
  assert.equal(panel.elements().find(element => element.props.id === 'extension-tab-skill_package').props['aria-selected'], true)
  assert.ok(!panel.text().includes('连接配置已保存；凭据保存失败'))
})

test('leaving interactive authorization prevents a late URL from starting or changing another connection', async t => {
  const panel = await mount(t, { config: { auth_type: 'oauth' } })
  await panel.click('授权并读取工具')
  const authorization = panel.sent.at(-1)
  await panel.click('技能包')
  authorization.respond({ authorization_url: 'https://auth.example.org/authorize?state=synthetic' }); await panel.flush()
  assert.ok(authorization.options.signal.aborted)
  assert.ok(!panel.text().includes('打开授权页面'))
  assert.ok(!panel.sent.some(call => call.url.endsWith('/catalog/refresh')))
})

test('shared templates default to connection settings without an empty tools tab', async t => {
  const sharedAsset = { id: 'shared-1', kind: 'mcp', name: 'Shared MCP', version: 1, enabled: true, owned: false, visibility: 'shared', credentials: {}, config: { url: 'https://shared.example/mcp', transport: 'streamable-http', auth_type: 'none' } }
  const panel = mountComponent(t, compiled, 'ExtensionManagerDialog', { initialTab: 'mcp', botId: 'public-bot', initialConnection: sharedAsset.id, onClose: () => {} }, [
    ['react-dom', { createPortal: value => value }], ['lucide-react', { X: 'X', Loader2: 'Loader2', ChevronDown: 'ChevronDown' }],
    ['./McpObservationPanel', { McpObservationPanel: 'McpObservationPanel' }], ['./McpCapacityPanel', { McpCapacityPanel: 'McpCapacityPanel' }],
    ['./ExtensionMarketPanel', { ExtensionMarketPanel: 'ExtensionMarketPanel' }],
  ])
  for (let i = 0; i < 4; i++) {
    for (const req of panel.sent.filter(c => !c.settled)) {
      if (req.url.endsWith('/api/extensions')) req.respond({ assets: [sharedAsset], secrets_available: true, can_manage_templates: false, mcp_access: { allowed: true, reason: '' } })
      else if (req.url.endsWith('/bindings')) req.respond({ personal: [], templates: [] })
      else if (req.url.includes('/jobs?')) req.respond({ jobs: [], next_cursor: null })
      else if (req.url.endsWith('/storage')) req.respond({ personal: {}, limits: {} })
      else if (req.url.endsWith('/catalog')) req.respond({ stale: true, catalog: null })
    }
    await panel.flush()
  }
  assert.ok(panel.button('创建个人连接'))
  assert.ok(!panel.elements().some(e => e.type === 'button' && panel.text(e) === '工具与使用'))
  assert.equal(panel.elements().find(e => e.props.id === 'mcp-content-connection').props.hidden, false)
})

test('authorized OAuth reuses catalog read instead of double refresh and unlinked tools stay saveable', async t => {
  const panel = await mount(t, { config: { auth_type: 'oauth' } })
  await panel.click('授权并读取工具')
  panel.sent.at(-1).respond({ authorized: true }); await panel.flush()
  assert.equal(panel.sent.filter(call => call.url.endsWith('/catalog/refresh')).length, 0)
  const catalogGet = panel.sent.find(call => !call.settled && call.method === 'GET' && call.url.endsWith('/catalog'))
  assert.ok(catalogGet)
  catalogGet.respond({ stale: false, catalog: { tools: [tool('lookup', { enabled: true, schema_digest: 'a'.repeat(64), risk: 'write', require_approval: true })], resources: [{ uri: 'doc://readme', name: 'README' }], resource_templates: [{ uriTemplate: 'doc://{id}' }], prompts: [{ name: 'help', description: 'Get help' }] } })
  await panel.flush()
  panel.sent.find(call => !call.settled && call.url.endsWith('/oauth/status'))?.respond({ asset_version: 2, authorized: true, expires_at: 2000000000, refresh_available: true, remote_revocation: null })
  await panel.flush()
  assert.ok(panel.text().includes('已发现的资源与提示'))
  assert.ok(panel.text().includes('doc://readme'))
  // When only tools exist and the user disables the only enabled tool while unlinked, footer preserves '保存工具选择'.
  selectTool(panel, 'lookup', false)
  assert.ok(panel.button('保存并关联当前智能体'))
  const panelToolsOnly = await mount(t, { snapshot: directory([tool('lookup', { enabled: true, schema_digest: 'a'.repeat(64), risk: 'write', require_approval: true })]) })
  selectTool(panelToolsOnly, 'lookup', false)
  assert.ok(panelToolsOnly.button('保存工具选择'))
  assert.equal(panelToolsOnly.button('保存工具选择').props.disabled, false)
})

test('typed api-key and custom header names sync credential fields cleanly', async t => {
  const panel = await mount(t, { config: { auth_type: 'api-key' } })
  await panel.click('连接设置')
  const apiKeyHeader = panel.elements().find(el => el.props['aria-label'] === 'API Key 请求头名称')
  assert.ok(apiKeyHeader && apiKeyHeader.props.value === 'X-API-Key')
  panel.elements().find(el => el.props['aria-label'] === '认证方式').props.onChange({ target: { value: 'headers' } }); panel.render()
  const customHeaders = panel.elements().find(el => el.props['aria-label'] === '自定义凭据头名称')
  customHeaders.props.onChange({ target: { value: 'X-Token, X-Org' } }); panel.render()
  assert.ok(panel.elements().some(el => el.props['aria-label'] === 'header.X-Token'))
  assert.ok(panel.elements().some(el => el.props['aria-label'] === 'header.X-Org'))
})
