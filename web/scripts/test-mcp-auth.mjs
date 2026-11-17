import assert from 'node:assert/strict'
import { test } from 'node:test'
import { compileComponent, mountComponent } from './test-mcp-observation.mjs'

const manager = await compileComponent('ExtensionManagerDialog')
async function mount(t, config = {}, properties = {}, revocation = null, strictReplay = false, tools = []) {
  let asset = { id: 'asset-auth', name: 'Synthetic auth', kind: 'mcp', visibility: 'personal', version: 2, enabled: true,
    config: { transport: 'streamable-http', url: 'https://synthetic.invalid/mcp', auth_type: 'client-credentials', client_id: 'test-client', oauth_issuer: 'https://auth.invalid', token_endpoint_auth_method: 'client_secret_basic', scopes: ['tools'], ...config },
    owned: true, credentials: { client_secret: { configured: true } }, ...properties }
  const panel = mountComponent(t, manager, 'ExtensionManagerDialog', { initialTab: 'mcp', botId: 'public-bot', initialConnection: asset.id, onClose: () => {} }, [
    ['react-dom', { createPortal: value => value }], ['lucide-react', { X: 'X', Loader2: 'Loader2' }],
    ['./SkillReviewPanel', { SkillReviewPanel: 'SkillReviewPanel', VersionDiffView: 'VersionDiffView' }],
    ['./McpObservationPanel', { McpObservationPanel: 'McpObservationPanel' }],
    ['./McpCapacityPanel', { McpCapacityPanel: 'McpCapacityPanel' }],
    ['./ExtensionMarketPanel', { ExtensionMarketPanel: 'ExtensionMarketPanel' }],
  ])
  if (strictReplay) panel.replayEffects()
  async function settleReads() {
    for (let round = 0; round < 5; round++) {
      for (const call of panel.sent.filter(call => !call.settled && (call.method === 'GET' || call.url.endsWith('/catalog/refresh')))) {
        if (call.url.endsWith('/api/extensions')) call.respond({ assets: [asset], secrets_available: true, mcp_access: { allowed: true, reason: '' }, can_manage_templates: false })
        else if (call.url.endsWith('/catalog') || call.url.endsWith('/catalog/refresh')) call.respond({ stale: false, catalog: { tools, resources: [], prompts: [] } })
        else if (call.url.endsWith('/oauth/status')) call.respond({ asset_version: asset.version, authorized: false, expires_at: null, remote_revocation: revocation })
        else if (call.url.endsWith('/bindings')) call.respond({ personal: [], templates: [] })
        else if (call.url.includes('/jobs?active_only=true')) call.respond({ jobs: [], next_cursor: null })
        else if (call.url.endsWith('/storage')) call.respond({ personal: {}, limits: {} })
        else if (call.url.endsWith('/versions')) call.respond({ versions: [] })
        else if (call.url.endsWith('/runtimes')) call.respond({ profiles: [], python: 'controlled', container_enabled: false })
        else assert.fail(`Unexpected GET ${call.url}`)
      }
      await panel.flush()
    }
  }
  await settleReads()
  if (asset.kind === 'mcp') await panel.click('连接设置')
  return { panel, settleReads, saved: () => asset, update: value => { asset = { ...asset, ...value } },
    field: label => panel.elements().find(element => element.props['aria-label'] === label),
    change(label, value) { const input = this.field(label); assert.ok(input, label); input.props.onChange({ target: { value } }); panel.render() },
  }
}

test('machine auth has typed issuer/client/scope controls and one save without secrets in config', async t => {
  const ctx = await mount(t)
  const { panel } = ctx
  assert.ok(!panel.text().includes('个人授权'))
  ctx.change('MCP 授权服务器 issuer', 'https://new-auth.invalid')
  ctx.change('OAuth scope', 'tools, reports')
  ctx.change('MCP 客户端密钥', 'test-replacement-secret')
  const revoke = panel.elements().find(element => element.type === 'button' && element.props.children === '撤销服务商令牌并断开')
  assert.ok(revoke.props.disabled, 'Saved actions must not use a changed draft')
  assert.equal(ctx.saved().config.oauth_issuer, 'https://auth.invalid')
  await panel.click('保存并连接')
  const save = panel.sent.find(call => !call.settled && call.method === 'PUT')
  const body = JSON.parse(save.options.body)
  assert.equal(body.config.oauth_issuer, 'https://new-auth.invalid')
  assert.deepEqual(body.config.scopes, ['tools', 'reports'])
  assert.ok(!save.options.body.includes('test-replacement-secret'))
  ctx.update({ config: body.config, version: 3, credentials: {} }); save.respond(ctx.saved()); await panel.flush()
  const credentials = panel.sent.find(call => !call.settled && call.method === 'PUT')
  assert.equal(JSON.parse(credentials.options.body).expected_version, 3)
  assert.equal(JSON.parse(credentials.options.body).values.client_secret, 'test-replacement-secret')
  ctx.update({ version: 4, credentials: { client_secret: { configured: true } } }); credentials.respond(ctx.saved()); await panel.flush()
  await ctx.settleReads()
  assert.equal(ctx.field('MCP 客户端密钥').props.value, '')
  assert.ok(!ctx.field('MCP 高级配置 JSON').props.value.includes('oauth_issuer'))
})

test('saving connection configuration cannot silently erase a pending tool permission review', async t => {
  const ctx = await mount(t, {}, {}, null, false, [{ name: 'report', schema_digest: 'synthetic-digest', inputSchema: {}, policy: { enabled: false, risk: 'write', require_approval: true } }])
  ctx.change('MCP 授权服务器 issuer', 'https://changed.invalid')
  const tools = ctx.panel.elements().find(element => element.type === 'McpToolList')
  assert.ok(tools)
  tools.props.onPolicyChange('report', { enabled: true }); ctx.panel.render()
  assert.ok(ctx.panel.button('保存并连接').props.disabled)
  assert.ok(ctx.panel.text().includes('请先保存工具选择'))
  await ctx.panel.click('保存工具选择')
  const policy = ctx.panel.sent.find(call => !call.settled && call.method === 'PUT')
  assert.ok(policy.url.endsWith('/setup'))
  policy.respond({ saved: true, bindings: null, catalog: { stale: false, catalog: { tools: [{ name: 'report', schema_digest: 'a'.repeat(64), policy: { enabled: true, risk: 'write', require_approval: true, schema_digest: 'a'.repeat(64) } }], resources: [], prompts: [] } } }); await ctx.panel.flush()
  assert.ok(!ctx.panel.button('保存并连接').props.disabled)
  assert.equal(ctx.field('MCP 授权服务器 issuer').props.value, 'https://changed.invalid', 'Reviewing a tool must retain the configuration draft')
})

test('private key uses a multiline PEM field and enterprise has separate IdP credentials', async t => {
  const ctx = await mount(t)
  ctx.change('认证方式', 'private-key-jwt')
  assert.equal(ctx.field('客户端签名私钥（PEM）').type, 'textarea')
  assert.ok(!ctx.field('MCP 客户端密钥'))
  ctx.change('客户端签名私钥（PEM）', 'test-private-key-draft')
  ctx.change('认证方式', 'enterprise')
  assert.equal(ctx.field('MCP 客户端密钥').props.value, '', 'Auth type switches must drop credential drafts')
  assert.ok(ctx.field('企业 IdP issuer') && ctx.field('企业 IdP client_id'))
  assert.equal(ctx.field('当前用户的企业登录令牌').props.type, 'password')
  assert.ok(ctx.panel.text().includes('TC Studio 登录不会自动授权外部服务'))
})

test('reading tools also confirms the connection and refreshes authorization facts', async t => {
  const ctx = await mount(t)
  assert.ok(ctx.panel.text().includes('未保存访问令牌'))
  await ctx.panel.click('工具与使用')
  await ctx.panel.click('重新读取工具')
  const action = ctx.panel.sent.find(call => !call.settled && call.method === 'POST')
  action.respond({ stale: false, catalog: { tools: [], resources: [], prompts: [] } }); await ctx.panel.flush()
  const status = ctx.panel.sent.find(call => !call.settled && call.url.endsWith('/oauth/status'))
  status.respond({ asset_version: 2, authorized: true, remote_revocation: null }); await ctx.panel.flush()
  assert.ok(ctx.panel.text().includes('已保存访问令牌'))
  assert.ok(!ctx.panel.text().includes('未保存访问令牌'))
  assert.equal(ctx.field('MCP 授权服务器 issuer').props.value, 'https://auth.invalid')
})

test('remote revoke uses saved version then reloads cleared local credentials and reports partial outcome', async t => {
  const ctx = await mount(t)
  await ctx.panel.click('撤销服务商令牌并断开')
  const action = ctx.panel.sent.find(call => !call.settled && call.method === 'POST')
  assert.ok(action.url.endsWith('/oauth/revoke'))
  assert.equal(JSON.parse(action.options.body).expected_version, 2)
  ctx.update({ version: 3, credentials: {} })
  action.respond({ disconnected: true, remote_revocation: { state: 'partial' } }); await ctx.panel.flush()
  await ctx.settleReads()
  assert.ok(ctx.panel.text().includes('部分令牌已撤销'))
  assert.equal(ctx.field('MCP 客户端密钥').props.placeholder, '尚未设置')
})

test('failed remote action still reloads before surfacing error, and explicit retry is labeled', async t => {
  const ctx = await mount(t, {}, {}, { state: 'unknown', retry_available: true, retry_after: 1 })
  assert.ok(ctx.panel.text().includes('远端结果未知'))
  await ctx.panel.click('重试远端撤销')
  const action = ctx.panel.sent.find(call => !call.settled && call.method === 'POST')
  ctx.update({ version: 3, credentials: {} })
  action.respond({ detail: { message: '此连接暂时忙，请稍后核对' } }, 429); await ctx.panel.flush()
  await ctx.settleReads()
  assert.ok(ctx.panel.text().includes('此连接暂时忙，请稍后核对'))
  assert.equal(ctx.field('MCP 客户端密钥').props.placeholder, '尚未设置')
})

test('local clear has distinct semantics and never calls remote revoke', async t => {
  const ctx = await mount(t)
  await ctx.panel.click('仅清除本地授权')
  const action = ctx.panel.sent.find(call => !call.settled && call.method === 'DELETE')
  assert.ok(action.url.endsWith('/oauth/token?expected_version=2'))
  ctx.update({ version: 3, credentials: {} }); action.respond({ disconnected: true }); await ctx.panel.flush()
  await ctx.settleReads()
  assert.ok(ctx.panel.text().includes('服务商授权未撤销'))
  assert.ok(!ctx.panel.sent.some(call => call.url.endsWith('/oauth/revoke')))
})

test('shared templates expose no credential fields or revoke action', async t => {
  const ctx = await mount(t, { auth_type: 'enterprise' }, { visibility: 'shared', owned: false, credentials: {} })
  assert.ok(!ctx.field('MCP 客户端密钥') && !ctx.field('当前用户的企业登录令牌'))
  assert.ok(!ctx.panel.text().includes('撤销服务商令牌并断开'))
  assert.ok(ctx.field('MCP 授权服务器 issuer').props.disabled)
})

test('switching from CIMD to a machine flow drops the incompatible hidden metadata URL', async t => {
  const ctx = await mount(t, { auth_type: 'oauth', client_metadata_url: 'https://client.invalid/metadata.json' })
  ctx.change('认证方式', 'client-credentials')
  await ctx.panel.click('保存并连接')
  const save = ctx.panel.sent.find(call => !call.settled && call.method === 'PUT')
  const body = JSON.parse(save.options.body)
  assert.equal(body.config.client_metadata_url, '')
  assert.equal(body.config.token_endpoint_auth_method, 'client_secret_basic')
  ctx.update({ version: 3, config: body.config }); save.respond(ctx.saved()); await ctx.panel.flush()
  await ctx.settleReads()
})

test('personal client resource fields survive unified save and shared clones can edit only personal permissions', async t => {
  const ctx = await mount(t, { auth_type: 'none', template_id: 'shared-template', template_version: 3 })
  for (const label of ['允许工作区 URI 请求', '允许模型采样请求']) {
    assert.equal(ctx.field(label).props.disabled, false)
    ctx.field(label).props.onChange({ target: { checked: true } }); ctx.panel.render()
  }
  await ctx.panel.click('添加工作区')
  ctx.change('工作区 1 名称', 'Synthetic remote')
  ctx.change('工作区 1 URI', 'file:///remote/project')
  ctx.change('模型采样 Token 上限', '512')
  await ctx.panel.click('保存并连接')
  const save = ctx.panel.sent.find(call => !call.settled && call.method === 'PUT')
  const body = JSON.parse(save.options.body)
  assert.equal(body.config.roots_enabled, true)
  assert.equal(body.config.sampling_enabled, true)
  assert.equal(body.config.sampling_max_tokens, 512)
  assert.deepEqual(body.config.roots, [{ name: 'Synthetic remote', uri: 'file:///remote/project' }])
  assert.equal(body.config.template_id, 'shared-template')
  ctx.update({ version: 3, config: body.config }); save.respond(ctx.saved()); await ctx.panel.flush()
  await ctx.settleReads()
  assert.equal(ctx.field('允许模型采样请求').props.checked, true)
  assert.equal(ctx.field('工作区 1 URI').props.value, 'file:///remote/project')
})

test('advanced JSON stays a draft instead of crashing typed authentication controls', async t => {
  const ctx = await mount(t)
  for (const draft of ['{"scopes":"bad"}', '{"roots":{}}', '{"secret_header_names":1}', 'null', '[1,2]', '{']) {
    assert.doesNotThrow(() => ctx.change('MCP 高级配置 JSON', draft))
    assert.equal(ctx.field('MCP 高级配置 JSON').props.value, draft)
    assert.equal(ctx.field('OAuth scope').props.value, 'tools')
  }
  await ctx.panel.click('保存并连接')
  assert.ok(ctx.panel.text().includes('高级配置'))
  assert.ok(!ctx.panel.sent.some(call => call.method === 'PUT'))
})

test('choosing a stdio template reports invalid JSON without throwing or discarding it', async t => {
  const ctx = await mount(t)
  const transport = ctx.panel.elements().find(element => element.type === 'select' && element.props.value === 'streamable-http')
  transport.props.onChange({ target: { value: 'stdio' } }); ctx.panel.render()
  ctx.change('MCP 高级配置 JSON', '{')
  const template = ctx.field('stdio 执行模板')
  assert.ok(template)
  assert.doesNotThrow(() => { template.props.onChange({ target: { value: 'approved-template' } }); ctx.panel.render() })
  assert.equal(ctx.field('MCP 高级配置 JSON').props.value, '{')
  assert.ok(ctx.panel.text().includes('高级配置'))
})

test('clearing a saved credential cannot silently discard unrelated unsaved configuration', async t => {
  const ctx = await mount(t)
  assert.equal(Boolean(ctx.panel.button('清除已保存的值').props.disabled), false)
  ctx.change('MCP 授权服务器 issuer', 'https://edited.invalid')
  assert.equal(ctx.panel.button('清除已保存的值').props.disabled, true)
  assert.equal(ctx.panel.button('重新读取工具').props.disabled, true)
  assert.equal(ctx.field('MCP 授权服务器 issuer').props.value, 'https://edited.invalid')
})

test('same event loop double submission starts exactly one connection save', async t => {
  const ctx = await mount(t)
  ctx.change('MCP 授权服务器 issuer', 'https://changed.invalid')
  const button = ctx.panel.button('保存并连接')
  assert.ok(!button.props.disabled, 'Exercise the enabled save action with a real draft')
  button.props.onClick(); button.props.onClick(); ctx.panel.render()
  const saves = ctx.panel.sent.filter(call => call.method === 'PUT')
  assert.equal(saves.length, 1)
  ctx.update({ version: 3 }); saves[0].respond(ctx.saved()); await ctx.panel.flush()
  await ctx.settleReads()
})

test('imported malformed typed fields are rejected before replacing the current form', async t => {
  const ctx = await mount(t)
  for (const values of [{ scopes: 'wrong' }, { roots: {} }, { roots: [null] }, { secret_header_names: 1 }]) {
    const file = ctx.panel.elements().find(element => element.type === 'input' && element.props.accept === '.json,application/json')
    file.props.onChange({ target: { files: [{ size: 30, text: async () => JSON.stringify({ name: 'bad-draft', config: { auth_type: 'oauth', ...values } }) }], value: '' } })
    await ctx.panel.flush()
    assert.ok(ctx.panel.elements().some(element => element.props.role === 'alert'))
    assert.equal(ctx.field('OAuth scope').props.value, 'tools')
    assert.ok(!ctx.panel.sent.some(call => call.method !== 'GET'))
  }
})

test('React StrictMode effect replay starts a fresh load and ignores the aborted mount', async t => {
  const ctx = await mount(t, {}, {}, null, true)
  const reads = ctx.panel.sent.filter(call => call.url === '/api/extensions')
  assert.equal(reads.length, 2)
  assert.ok(reads[0].options.signal.aborted)
  assert.equal(ctx.field('OAuth scope').props.value, 'tools')
})

test('skill export failure is displayed and releases controls without an unhandled rejection', async t => {
  const ctx = await mount(t, {}, { kind: 'skill_package', install: { version_id: 'version-a', generation: 1, enabled: true } })
  await ctx.panel.click('导出已安装版本')
  const alert = ctx.panel.elements().find(element => element.props.role === 'alert')
  assert.ok(alert && ctx.panel.text(alert).length > 0)
  assert.equal(Boolean(ctx.panel.button('导出已安装版本').props.disabled), false)
})
